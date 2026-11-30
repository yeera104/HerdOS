import os
from collections import Counter, defaultdict
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, selectinload

from .database import get_db, init_db
from .importer import import_workbook, preview_workbook
from .models import Animal, AnimalEvent, ImportHistory
from .security import create_token, decode_token, verify_admin

STATUS_RU = {
    "in_herd": "В стаде",
    "sold": "Продан",
    "culled": "Выбракован",
    "dead": "Пал",
    "left": "Выбыл",
}
REASONS = {
    "no_inzh": "Нет ИНЖ",
    "no_mother": "Не указана мать (собственное воспроизводство)",
    "no_calving": "Дойная корова: в журнале нет отёлов",
    "no_milk": "Дойная корова: нет контрольных доек",
    "no_vet": "Нет ветеринарных мероприятий",
}
ROLE_PERMISSIONS = {
    "manager": {"animals:read", "imports:read", "import:run"},
    "zootechnician": {"animals:read", "imports:read", "import:run"},
    "veterinarian": {"animals:read"},
    "operator": {"animals:read"},
    "demo_master": {"animals:read"},
    "demo_admin": {"animals:read", "imports:read", "import:run"},
}
DEMO_ROLES = {
    "master": {"role": "demo_master", "label": "Мастер"},
    "admin": {"role": "demo_admin", "label": "Администратор"},
}
MAX_UPLOAD_BYTES = 25 * 1024 * 1024


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(title="HerdOS API", version="1.0.0", lifespan=lifespan)
origins = [
    item.strip()
    for item in os.getenv(
        "HERDOS_CORS_ORIGINS",
        "https://yeera104.github.io,http://localhost:8000,http://127.0.0.1:8000",
    ).split(",")
    if item.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)


def _role_permissions(role: str) -> list[str]:
    return sorted(ROLE_PERMISSIONS.get(role, set()))


def _user_payload(username: str, role: str) -> dict:
    demo_label = next((item["label"] for item in DEMO_ROLES.values() if item["role"] == role), None)
    full_name = f"{demo_label} (демо)" if demo_label else os.getenv("HERDOS_ADMIN_NAME", username)
    return {"username": username, "full_name": full_name, "role": role}


def _current_user(authorization: str | None = Header(default=None)) -> dict:
    if not authorization:
        raise HTTPException(status_code=401, detail="Требуется войти в систему")
    scheme, _, token = authorization.partition(" ")
    if scheme.casefold() != "bearer" or not token:
        raise HTTPException(status_code=401, detail="Некорректный токен авторизации")
    claims = decode_token(token)
    if not claims or not claims.get("sub") or claims.get("role") not in ROLE_PERMISSIONS:
        raise HTTPException(status_code=401, detail="Сессия истекла, войдите снова")
    return {"username": claims["sub"], "role": claims["role"]}


def _require(permission: str):
    def check(user: dict = Depends(_current_user)) -> dict:
        if permission not in ROLE_PERMISSIONS.get(user["role"], set()):
            raise HTTPException(status_code=403, detail="Недостаточно прав")
        return user

    return check


def _brief(animal: Animal) -> dict:
    return {
        "id": animal.id,
        "inzh": animal.inzh,
        "inv_no": animal.inv_no,
        "name": animal.name,
        "sex": animal.sex,
        "birth_date": animal.birth_date,
        "group": animal.group_name,
        "status": animal.status,
        "status_ru": STATUS_RU.get(animal.status, animal.status),
    }


def _is_milking(group_name: str | None) -> bool:
    name = (group_name or "").casefold()
    return "дойн" in name or "раздой" in name or "новотел" in name


def _incomplete(animals: list[Animal], db: Session) -> dict[str, list[str]]:
    ids = {animal.id for animal in animals}
    if not ids:
        return {}
    event_rows = db.scalars(
        select(AnimalEvent).where(AnimalEvent.animal_id.in_(ids))
    )
    has_calving: set[str] = set()
    has_milk: set[str] = set()
    has_vet: set[str] = set()
    for event in event_rows:
        if event.kind == "calving":
            has_calving.add(event.animal_id)
        if event.kind == "milk":
            has_milk.add(event.animal_id)
        if event.kind in {"medical", "vaccination", "test"}:
            has_vet.add(event.animal_id)
    result = {}
    for animal in animals:
        reasons = []
        if not animal.inzh:
            reasons.append("no_inzh")
        if animal.origin_type == "own" and not animal.mother_id:
            reasons.append("no_mother")
        if _is_milking(animal.group_name) and animal.id not in has_calving:
            reasons.append("no_calving")
        if _is_milking(animal.group_name) and animal.id not in has_milk:
            reasons.append("no_milk")
        if animal.id not in has_vet:
            reasons.append("no_vet")
        if reasons:
            result[animal.id] = reasons
    return result


@app.get("/", include_in_schema=False)
def root():
    return {"service": "HerdOS API", "docs": "/docs"}


@app.get("/api/health", tags=["system"])
def health():
    return {"status": "ok"}


@app.get("/api/auth/demo-accounts", tags=["auth"])
def demo_accounts():
    return [{"role": key, "label": value["label"]} for key, value in DEMO_ROLES.items()]


@app.post("/api/auth/demo/{role}", tags=["auth"])
def demo_login(role: str):
    demo_role = DEMO_ROLES.get(role)
    if demo_role is None:
        raise HTTPException(status_code=404, detail="Неизвестная демо-роль")
    if len(os.getenv("HERDOS_JWT_SECRET", "")) < 32:
        raise HTTPException(status_code=503, detail="Демо-режим не настроен: отсутствует HERDOS_JWT_SECRET")
    role_name = demo_role["role"]
    username = f"demo-{role}"
    return {
        "access_token": create_token(username, role_name),
        "token_type": "bearer",
        "user": _user_payload(username, role_name),
        "permissions": _role_permissions(role_name),
    }


@app.post("/api/auth/login", tags=["auth"])
def login(username: str = Form(), password: str = Form()):
    admin_username = os.getenv("HERDOS_ADMIN_USERNAME", "").strip().lower()
    secret = os.getenv("HERDOS_JWT_SECRET", "")
    if not admin_username or not os.getenv("HERDOS_ADMIN_PASSWORD") or len(secret) < 32:
        raise HTTPException(
            status_code=503,
            detail="Владелец сайта должен настроить HERDOS_ADMIN_USERNAME, HERDOS_ADMIN_PASSWORD и HERDOS_JWT_SECRET",
        )
    if not verify_admin(username, password):
        raise HTTPException(status_code=401, detail="Неверный логин или пароль")
    role = os.getenv("HERDOS_ADMIN_ROLE", "manager").strip().lower()
    if role not in ROLE_PERMISSIONS:
        raise HTTPException(status_code=500, detail="HERDOS_ADMIN_ROLE содержит неизвестную роль")
    user = _user_payload(admin_username, role)
    return {
        "access_token": create_token(admin_username, role),
        "token_type": "bearer",
        "user": user,
        "permissions": _role_permissions(role),
    }


@app.get("/api/auth/me", tags=["auth"])
def me(user: dict = Depends(_current_user)):
    return {
        "user": _user_payload(user["username"], user["role"]),
        "permissions": _role_permissions(user["role"]),
    }


@app.get("/api/herd/summary", tags=["herd"])
def herd_summary(_: dict = Depends(_require("animals:read")), db: Session = Depends(get_db)):
    animals = list(db.scalars(select(Animal)))
    by_status = Counter(animal.status for animal in animals)
    group_counts = Counter(
        animal.group_name for animal in animals
        if animal.status == "in_herd" and animal.group_name
    )
    groups = [{"name": name, "count": count} for name, count in sorted(group_counts.items())]
    current = [animal for animal in animals if animal.status == "in_herd"]
    missing = _incomplete(current, db)
    reason_counts = Counter(reason for reasons in missing.values() for reason in reasons)
    med_events = list(db.scalars(
        select(AnimalEvent).where(AnimalEvent.kind == "medical")
    ))
    reference_date = max((event.event_date for event in med_events), default=None)
    withdrawals = []
    if reference_date:
        lower_bound = reference_date - timedelta(days=40)
        animals_by_id = {animal.id: animal for animal in current}
        for event in med_events:
            animal = animals_by_id.get(event.animal_id)
            if not animal or event.event_date < lower_bound:
                continue
            payload = event.payload or {}
            days = int(payload.get("milk_withdrawal_days") or 0)
            end_date = event.event_date + timedelta(days=int(payload.get("course_days") or 0) + days)
            if days > 0 and end_date >= reference_date:
                withdrawals.append({
                    "id": animal.id,
                    "inzh": animal.inzh,
                    "inv_no": animal.inv_no,
                    "name": animal.name,
                    "disease": payload.get("disease") or event.title,
                    "drug": payload.get("drug"),
                    "treated": event.event_date,
                    "until": end_date,
                })
        withdrawals.sort(key=lambda item: item["until"])
    last_import = db.scalar(
        select(ImportHistory).where(ImportHistory.status == "committed").order_by(ImportHistory.id.desc())
    )
    return {
        "total_animals": len(animals),
        "in_herd": by_status.get("in_herd", 0),
        "by_status": {STATUS_RU.get(status, status): count for status, count in by_status.items()},
        "groups": groups,
        "incomplete_total": len(missing),
        "incomplete_reasons": [
            {"code": code, "title": REASONS[code], "count": count}
            for code, count in reason_counts.items()
        ],
        "last_import": None if last_import is None else {
            "id": last_import.id,
            "filename": last_import.filename,
            "finished_at": last_import.finished_at,
        },
        "milk_withdrawal": {"as_of": reference_date, "items": withdrawals},
    }


@app.get("/api/herd/incomplete", tags=["herd"])
def herd_incomplete(
    reason: str | None = None,
    limit: int = Query(default=200, ge=1, le=1000),
    _: dict = Depends(_require("animals:read")),
    db: Session = Depends(get_db),
):
    if reason is not None and reason not in REASONS:
        raise HTTPException(status_code=400, detail="Неизвестный тип неполной истории")
    animals = list(db.scalars(
        select(Animal).where(Animal.status == "in_herd").options(selectinload(Animal.identifiers))
    ))
    incomplete = _incomplete(animals, db)
    selected = [animal for animal in animals if animal.id in incomplete and (
        reason is None or reason in incomplete[animal.id]
    )][:limit]
    return [
        {**_brief(animal), "reasons": [REASONS[item] for item in incomplete[animal.id]]}
        for animal in selected
    ]


@app.get("/api/animals", tags=["animals"])
def search_animals(
    q: str = "",
    status: str | None = None,
    group: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    _: dict = Depends(_require("animals:read")),
    db: Session = Depends(get_db),
):
    animals = list(db.scalars(select(Animal).options(selectinload(Animal.identifiers))))
    query = q.strip().casefold()
    matches = []
    for animal in animals:
        if status and animal.status != status:
            continue
        if group and animal.group_name != group:
            continue
        identifiers = [identifier.value.casefold() for identifier in animal.identifiers]
        searchable = [animal.inzh or "", animal.name or "", animal.inv_no or "", *identifiers]
        if query and not any(query in value.casefold() for value in searchable):
            continue
        matches.append(animal)
    matches.sort(key=lambda animal: (
        animal.status != "in_herd",
        animal.inv_no or "",
        -(animal.birth_date.toordinal() if animal.birth_date else 0),
    ))
    return {"total": len(matches), "items": [_brief(item) for item in matches[offset:offset + limit]]}


@app.get("/api/animals/{animal_id}/passport", tags=["animals"])
def animal_passport(
    animal_id: str,
    _: dict = Depends(_require("animals:read")),
    db: Session = Depends(get_db),
):
    animal = db.scalar(
        select(Animal).where(Animal.id == animal_id)
        .options(selectinload(Animal.identifiers), selectinload(Animal.events))
    )
    if animal is None:
        raise HTTPException(status_code=404, detail="Животное не найдено")
    mother = db.get(Animal, animal.mother_id) if animal.mother_id else None
    offspring = list(db.scalars(
        select(Animal).where(Animal.mother_id == animal.id).order_by(Animal.birth_date)
    ))
    events = sorted(animal.events, key=lambda event: (event.event_date, event.id))
    timeline = []
    if animal.birth_date:
        timeline.append({
            "date": animal.birth_date,
            "type": "birth",
            "title": "Рождение",
            "details": "",
            "link": str(mother.id) if mother else None,
        })
    for event in events:
        timeline.append({
            "date": event.event_date,
            "type": event.kind,
            "title": event.title,
            "details": event.details,
            "link": (event.payload or {}).get("calf_id"),
        })
    milk_by_lactation: dict[int | None, list[AnimalEvent]] = defaultdict(list)
    for event in events:
        if event.kind == "milk":
            milk_by_lactation[(event.payload or {}).get("lactation_no")].append(event)
    lactations = []
    for number, readings in sorted(milk_by_lactation.items(), key=lambda item: (item[0] is None, item[0] or 0)):
        valid = [
            (event.payload or {}).get("milk_kg")
            for event in readings
            if (event.payload or {}).get("milk_kg") is not None
            and not (event.payload or {}).get("quality_flag")
        ]
        lactations.append({
            "lactation": number,
            "tests": len(readings),
            "first": readings[0].event_date,
            "last": readings[-1].event_date,
            "avg_kg": round(sum(valid) / len(valid), 1) if valid else None,
            "max_kg": max(valid) if valid else None,
        })
    incomplete = _incomplete([animal], db).get(animal.id, []) if animal.status == "in_herd" else []
    counts = Counter(event.kind for event in events)
    return {
        "animal": {
            **_brief(animal),
            "breed": animal.breed,
            "origin": animal.origin_type,
            "origin_detail": animal.origin_detail,
            "foreign_no": animal.foreign_no,
            "arrival_date": animal.arrival_date,
            "note": animal.note,
        },
        "mother": None if mother is None else {
            "id": mother.id,
            "inzh": mother.inzh,
            "inv_no": mother.inv_no,
            "name": mother.name,
        },
        "father": None,
        "father_raw": animal.father_raw,
        "identifiers": [
            {
                "kind": item.kind,
                "value": item.value,
                "from": item.valid_from,
                "to": item.valid_to,
            }
            for item in animal.identifiers
            if item.kind != "key"
        ],
        "offspring": [
            {
                "id": item.id,
                "inzh": item.inzh,
                "inv_no": item.inv_no,
                "sex": item.sex,
                "birth_date": item.birth_date,
            }
            for item in offspring
        ],
        "lactations": lactations,
        "timeline": timeline,
        "counts": {
            "breedings": counts.get("breeding", 0),
            "calvings": counts.get("calving", 0),
            "milk_tests": counts.get("milk", 0),
            "medical": counts.get("medical", 0),
            "vaccinations": counts.get("vaccination", 0) + counts.get("test", 0),
            "movements": counts.get("movement", 0),
        },
        "incomplete": [REASONS[code] for code in incomplete],
    }


async def _upload_bytes(file: UploadFile) -> bytes:
    filename = Path(file.filename or "").name
    if Path(filename).suffix.casefold() not in {".xlsx", ".xlsm"}:
        raise HTTPException(status_code=415, detail="Загрузите книгу в формате .xlsx или .xlsm")
    content = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Размер файла превышает 25 МБ")
    if not content:
        raise HTTPException(status_code=400, detail="Файл пуст")
    return content


@app.get("/api/import/history", tags=["imports"])
def import_history(
    limit: int = Query(default=8, ge=1, le=50),
    _: dict = Depends(_require("imports:read")),
    db: Session = Depends(get_db),
):
    rows = db.scalars(select(ImportHistory).order_by(ImportHistory.id.desc()).limit(limit))
    return [{
        "id": item.id,
        "filename": item.filename,
        "status": item.status,
        "started_at": item.started_at,
        "finished_at": item.finished_at,
        "stats": item.stats,
    } for item in rows]


@app.post("/api/import/preview", tags=["imports"])
async def import_preview(
    file: UploadFile = File(),
    _: dict = Depends(_require("import:run")),
    db: Session = Depends(get_db),
):
    content = await _upload_bytes(file)
    try:
        return preview_workbook(content, db)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/import/commit", tags=["imports"])
async def import_commit(
    file: UploadFile = File(),
    _: dict = Depends(_require("import:run")),
    db: Session = Depends(get_db),
):
    content = await _upload_bytes(file)
    filename = Path(file.filename or "herdos.xlsx").name
    try:
        result = import_workbook(content, filename, db)
        db.commit()
        return result
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SQLAlchemyError:
        db.rollback()
        raise
