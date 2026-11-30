import hashlib
import io
import json
import re
import unicodedata
import uuid
import zipfile
from datetime import date, datetime, timezone
from typing import Any

from openpyxl import load_workbook
from openpyxl.utils.datetime import from_excel
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from .models import Animal, AnimalEvent, AnimalIdentifier, ImportHistory

SHEETS = {
    "animals": ("Реестр", "Животные"),
    "breedings": ("Осеменения",),
    "calvings": ("Отёлы", "Отелы"),
    "milk": ("Контрольные дойки",),
    "medical": ("Ветжурнал", "Ветеринарный журнал"),
    "vaccinations": ("Ветмероприятия", "Ветеринарные мероприятия"),
    "movements": ("Перемещения",),
    "disposals": ("Выбытие",),
    "bulls": ("Быки",),
}
ENTITY_LABELS = {
    "animals": "Реестр животных",
    "breedings": "Осеменения",
    "calvings": "Отёлы",
    "milk": "Контрольные дойки",
    "medical": "Ветжурнал",
    "vaccinations": "Ветмероприятия",
    "movements": "Перемещения",
    "disposals": "Выбытие",
    "bulls": "Быки",
}
EVENT_SHEETS = ("breedings", "calvings", "milk", "medical", "vaccinations", "movements", "disposals")


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return " ".join(unicodedata.normalize("NFC", str(value)).strip().split())


def _key(value: Any) -> str:
    return re.sub(r"[\W_]+", "", _text(value).casefold(), flags=re.UNICODE)


def _value(row: dict[str, Any], *names: str) -> Any:
    normalized = {_key(k): v for k, v in row.items()}
    for name in names:
        key = _key(name)
        if key in normalized:
            return normalized[key]
    return None


def normalize_inzh(value: Any) -> str | None:
    result = re.sub(r"\s+", "", _text(value)).upper()
    if not result:
        return None
    if re.fullmatch(r"T\d{9}", result):
        result = "KZ" + result
    return result


def normalize_inv(value: Any) -> str | None:
    result = _text(value)
    if not result:
        return None
    if result.endswith(".0") and result[:-2].isdigit():
        result = result[:-2]
    return result


def _date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)) and value > 0:
        try:
            converted = from_excel(value)
            return converted.date() if isinstance(converted, datetime) else converted
        except (OverflowError, ValueError):
            return None
    raw = _text(value)
    for pattern in ("%d.%m.%Y", "%d.%m.%y", "%d/%m/%Y", "%d/%m/%y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(raw, pattern).date()
        except ValueError:
            continue
    return None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    raw = _text(value).replace(" ", "").replace(",", ".")
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _json_value(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return _text(value)


def _read_rows(sheet) -> list[dict[str, Any]]:
    iterator = sheet.iter_rows(values_only=True)
    headers = next(iterator, None)
    if not headers:
        return []
    names = [_text(value) for value in headers]
    rows = []
    for values in iterator:
        if not any(value is not None and _text(value) for value in values):
            continue
        rows.append({name: value for name, value in zip(names, values) if name})
    return rows


def parse_workbook(data: bytes) -> dict:
    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        raise ValueError("Не удалось прочитать Excel-файл. Проверьте, что это корректная книга .xlsx или .xlsm.") from exc

    by_name = {_key(name): name for name in workbook.sheetnames}
    sheets: dict[str, dict] = {}
    rows: dict[str, list[dict[str, Any]]] = {}
    for entity, aliases in SHEETS.items():
        sheet_name = next((by_name.get(_key(alias)) for alias in aliases if by_name.get(_key(alias))), None)
        if sheet_name:
            sheet_rows = _read_rows(workbook[sheet_name])
            rows[entity] = sheet_rows
            sheets[entity] = {"status": "ok", "rows": len(sheet_rows)}
        else:
            rows[entity] = []
            sheets[entity] = {"status": "missing", "rows": 0}
    workbook.close()
    return {"rows": rows, "sheets": sheets}


def preview_workbook(data: bytes, db: Session) -> dict:
    parsed = parse_workbook(data)
    has_registry = parsed["sheets"]["animals"]["status"] == "ok"
    missing = [ENTITY_LABELS[key] for key, sheet in parsed["sheets"].items() if sheet["status"] != "ok"]
    events = {key: parsed["sheets"][key]["rows"] for key in EVENT_SHEETS}
    events = {key: count for key, count in events.items() if count}
    warning_count = len(missing)
    valid_animals = [
        row for row in parsed["rows"]["animals"]
        if normalize_inv(_value(row, "Инв. №", "Инв №")) or normalize_inzh(_value(row, "ИНЖ"))
    ]
    invalid_animal_rows = len(parsed["rows"]["animals"]) - len(valid_animals)
    issue_rows = []
    if warning_count:
        issue_rows.append({
            "severity": "warning",
            "title": "В книге отсутствуют некоторые листы",
            "count": warning_count,
            "examples": [{"sheet": label, "row": 1, "message": "Лист не найден; этот раздел не будет импортирован."} for label in missing[:5]],
        })
    if invalid_animal_rows:
        issue_rows.append({
            "severity": "error",
            "title": "В реестре есть строки без ИНЖ и инвентарного номера",
            "count": invalid_animal_rows,
            "examples": [{"sheet": "Реестр", "row": 2, "message": "Для создания карточки нужен хотя бы один идентификатор животного."}],
        })
    if not valid_animals:
        issue_rows.append({
            "severity": "error",
            "title": "В листе «Реестр» нет строк животных",
            "count": 1,
            "examples": [{"sheet": "Реестр", "row": 1, "message": "Добавьте заголовки и хотя бы одну запись."}],
        })
    digest = hashlib.sha256(data).hexdigest()
    prior = db.scalar(select(ImportHistory).where(ImportHistory.content_hash == digest))
    return {
        "can_commit": bool(has_registry and valid_animals),
        "reason": None if has_registry and valid_animals else "Не найден заполненный лист «Реестр» с ИНЖ или инвентарными номерами.",
        "sheets": parsed["sheets"],
        "entities": ENTITY_LABELS,
        "stats": {
            "animals_total": len(valid_animals),
            "events": events,
        },
        "totals": {"fixed": 0, "review": 0, "warning": warning_count, "error": invalid_animal_rows + int(not valid_animals)},
        "issues": issue_rows,
        "already_imported_as": prior.filename if prior else None,
    }


def _origin(value: Any) -> tuple[str | None, str | None]:
    raw = _text(value)
    lowered = raw.casefold()
    if not raw:
        return None, None
    if any(word in lowered for word in ("собств", "свой", "own")):
        return "own", raw
    if "импорт" in lowered or "import" in lowered:
        return "import", raw
    if "покуп" in lowered or "куплен" in lowered or "purchase" in lowered:
        return "purchase", raw
    return "other", raw


def _status(value: Any) -> str:
    lowered = _text(value).casefold()
    if any(word in lowered for word in ("в стаде", "стадо", "in_herd")):
        return "in_herd"
    if any(word in lowered for word in ("выбрак", "culled")):
        return "culled"
    if any(word in lowered for word in ("погиб", "пала", "гибель", "dead")):
        return "dead"
    if any(word in lowered for word in ("продаж", "продан", "sale", "реализ")):
        return "sold"
    if any(word in lowered for word in ("выбыл", "выбыла", "left")):
        return "left"
    return "unknown"


def _sex(value: Any) -> str | None:
    lowered = _text(value).casefold()
    if lowered in {"f", "ж", "т", "тёлочка", "телочка", "тёлка", "телка", "самка"}:
        return "F"
    if lowered in {"m", "м", "б", "бычок", "самец"}:
        return "M"
    return None


def _display_status(value: str) -> str:
    return {
        "in_herd": "В стаде",
        "sold": "Продан",
        "culled": "Выбракован",
        "dead": "Пал",
        "left": "Выбыл",
    }.get(value, value)


def _make_resolvers(animals: list[Animal]):
    by_inv: dict[str, list[Animal]] = {}
    by_inzh: dict[str, Animal] = {}
    by_name: dict[str, list[Animal]] = {}

    def add(animal: Animal) -> None:
        if animal.inzh:
            by_inzh[animal.inzh] = animal
        if animal.name:
            named = by_name.setdefault(animal.name.casefold(), [])
            if all(candidate.id != animal.id for candidate in named):
                named.append(animal)
        values = {i.value for i in animal.identifiers if i.kind == "inv"}
        if animal.inv_no:
            values.add(animal.inv_no)
        for value in values:
            candidates = by_inv.setdefault(value, [])
            if all(candidate.id != animal.id for candidate in candidates):
                candidates.append(animal)

    for animal in animals:
        add(animal)

    def resolve_inv(value: Any, event_date: date | None) -> Animal | None:
        inv = normalize_inv(value)
        candidates = by_inv.get(inv or "", [])

        def rank(animal: Animal) -> tuple:
            starts = [i.valid_from for i in animal.identifiers if i.kind == "inv" and i.value == inv and i.valid_from]
            ends = [i.valid_to for i in animal.identifiers if i.kind == "inv" and i.value == inv and i.valid_to]
            start = min(starts or ([animal.birth_date] if animal.birth_date else []), default=date.min)
            end = min(ends, default=date.max)
            if event_date and start <= event_date <= end:
                return (0, -start.toordinal())
            if event_date:
                return (1, abs(event_date.toordinal() - start.toordinal()))
            return (0 if animal.status == "in_herd" else 1, -start.toordinal())

        if not candidates:
            return None
        best = min(candidates, key=rank)
        if event_date and rank(best)[0] != 0:
            return None
        return best

    def resolve_inzh(value: Any) -> Animal | None:
        return by_inzh.get(normalize_inzh(value) or "")

    def resolve_name(value: Any) -> list[Animal]:
        return by_name.get(_text(value).casefold(), [])

    return add, resolve_inv, resolve_inzh, resolve_name


def _add_identifier(
    db: Session,
    animal: Animal,
    kind: str,
    value: str | None,
    valid_from: date | None = None,
    identifiers: dict[tuple[str, str, str], AnimalIdentifier] | None = None,
) -> None:
    if not value:
        return
    key = (animal.id, kind, value)
    existing = identifiers.get(key) if identifiers is not None else db.scalar(select(AnimalIdentifier).where(
        AnimalIdentifier.animal_id == animal.id,
        AnimalIdentifier.kind == kind,
        AnimalIdentifier.value == value,
    ))
    if existing is None:
        existing = AnimalIdentifier(animal=animal, kind=kind, value=value, valid_from=valid_from)
        db.add(existing)
        if identifiers is not None:
            identifiers[key] = existing
    elif valid_from and (existing.valid_from is None or valid_from < existing.valid_from):
        existing.valid_from = valid_from


def _animal_from_registry(
    db: Session,
    row: dict,
    row_number: int,
    animals: dict[str, Animal] | None = None,
    identifiers: dict[tuple[str, str, str], AnimalIdentifier] | None = None,
) -> tuple[Animal | None, bool]:
    inv = normalize_inv(_value(row, "Инв. №", "Инв №"))
    inzh = normalize_inzh(_value(row, "ИНЖ"))
    birth_date = _date(_value(row, "Дата рождения"))
    arrival_date = _date(_value(row, "Дата поступления"))
    if not inv and not inzh:
        return None, False
    identity = f"inzh:{inzh}" if inzh else f"anon:{inv}:{birth_date.isoformat() if birth_date else row_number}"
    animal = animals.get(identity) if animals is not None else db.scalar(
        select(Animal).where(Animal.identity_key == identity)
    )
    created = animal is None
    if created:
        animal = Animal(id=str(uuid.uuid4()), identity_key=identity, status="in_herd")
        db.add(animal)
        if animals is not None:
            animals[identity] = animal
    animal.inzh = inzh or animal.inzh
    animal.inv_no = inv or animal.inv_no
    animal.name = _text(_value(row, "Кличка")) or animal.name
    animal.sex = _sex(_value(row, "Пол")) or animal.sex
    animal.breed = _text(_value(row, "Порода")) or animal.breed
    animal.birth_date = birth_date or animal.birth_date
    animal.mother_ref = _text(_value(row, "Мать")) or animal.mother_ref
    animal.father_raw = _text(_value(row, "Отец")) or animal.father_raw
    animal.origin_type, animal.origin_detail = _origin(_value(row, "Происхождение"))
    animal.foreign_no = _text(_value(row, "Номер страны происхождения")) or animal.foreign_no
    animal.arrival_date = arrival_date or animal.arrival_date
    animal.group_name = _text(_value(row, "Группа")) or animal.group_name
    animal.status = _status(_value(row, "Статус"))
    animal.note = _text(_value(row, "Примечание")) or animal.note
    animal.raw_data = {key: _json_value(value) for key, value in row.items()}
    _add_identifier(db, animal, "inzh", inzh, birth_date, identifiers)
    _add_identifier(db, animal, "inv", inv, birth_date or arrival_date, identifiers)
    return animal, created


def _create_orphan(
    db: Session,
    inv: str,
    inzh: str | None,
    birth_date: date | None,
    sex: str | None,
    key_extra: str,
    animals: dict[str, Animal] | None = None,
    identifiers: dict[tuple[str, str, str], AnimalIdentifier] | None = None,
) -> Animal:
    key = f"orphan:{inzh or inv}:{birth_date.isoformat() if birth_date else 'unknown'}:{key_extra}"
    animal = animals.get(key) if animals is not None else db.scalar(select(Animal).where(Animal.identity_key == key))
    if animal:
        return animal
    animal = Animal(
        id=str(uuid.uuid4()),
        identity_key=key,
        inzh=inzh,
        inv_no=inv,
        sex=sex,
        birth_date=birth_date,
        origin_type="own",
        status="in_herd",
    )
    db.add(animal)
    if animals is not None:
        animals[key] = animal
    _add_identifier(db, animal, "inzh", inzh, birth_date, identifiers)
    _add_identifier(db, animal, "inv", inv, birth_date, identifiers)
    return animal


def _event(
    db: Session,
    seen: set[str],
    animal: Animal | None,
    event_date: date | None,
    kind: str,
    title: str,
    details: str,
    payload: dict,
) -> bool:
    if not animal or not event_date:
        return False
    stable = json.dumps(
        [animal.id, event_date.isoformat(), kind, payload],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    digest = hashlib.sha256(stable.encode("utf-8")).hexdigest()
    if digest in seen:
        return False
    seen.add(digest)
    db.add(AnimalEvent(
        animal_id=animal.id,
        event_date=event_date,
        kind=kind,
        title=title,
        details=details,
        payload=payload,
        event_key=digest,
    ))
    return True


def _rows(parsed: dict, entity: str) -> list[dict]:
    return parsed["rows"].get(entity, [])


def import_workbook(data: bytes, filename: str, db: Session) -> dict:
    digest = hashlib.sha256(data).hexdigest()
    previous = db.scalar(select(ImportHistory).where(ImportHistory.content_hash == digest))
    if previous:
        return {
            "stats": {
                "animals_created": 0,
                "events_inserted": 0,
                "events_skipped_existing": {"all": previous.stats.get("events_inserted", 0)},
            },
            "already_imported_as": previous.filename,
        }

    parsed = parse_workbook(data)
    if not _rows(parsed, "animals") or not any(
        normalize_inv(_value(row, "Инв. №", "Инв №")) or normalize_inzh(_value(row, "ИНЖ"))
        for row in _rows(parsed, "animals")
    ):
        raise ValueError("Не найден заполненный лист «Реестр» с ИНЖ или инвентарными номерами.")

    existing_animals = list(db.scalars(select(Animal).options(selectinload(Animal.identifiers))))
    animal_index = {animal.identity_key: animal for animal in existing_animals}
    identifier_index = {
        (identifier.animal_id, identifier.kind, identifier.value): identifier
        for animal in existing_animals
        for identifier in animal.identifiers
    }
    animals_created = 0
    registry_animals = []
    for row_number, row in enumerate(_rows(parsed, "animals"), start=2):
        animal, created = _animal_from_registry(db, row, row_number, animal_index, identifier_index)
        registry_animals.append(animal)
        animals_created += int(created)
    db.flush()
    add_animal, resolve_inv, resolve_inzh, resolve_name = _make_resolvers(list(animal_index.values()))

    for row in _rows(parsed, "disposals"):
        event_date = _date(_value(row, "Дата"))
        inzh = normalize_inzh(_value(row, "ИНЖ"))
        animal = resolve_inzh(inzh)
        if animal and event_date:
            for identifier in animal.identifiers:
                if identifier.kind == "inv" and identifier.value == animal.inv_no:
                    identifier.valid_to = event_date

    for row in _rows(parsed, "calvings"):
        event_date = _date(_value(row, "Дата отёла", "Дата отела"))
        calf_inv = normalize_inv(_value(row, "Инв. № телёнка", "Инв. № теленка"))
        if not calf_inv:
            continue
        if resolve_inv(calf_inv, event_date) is None:
            calf = _create_orphan(
                db, calf_inv, None, event_date, _sex(_value(row, "Пол телёнка", "Пол теленка")),
                "calf", animal_index, identifier_index,
            )
            add_animal(calf)
            animals_created += 1

    for row in _rows(parsed, "disposals"):
        event_date = _date(_value(row, "Дата"))
        inzh = normalize_inzh(_value(row, "ИНЖ"))
        inv = normalize_inv(_value(row, "Инв. №", "Инв №"))
        if not resolve_inzh(inzh) and not resolve_inv(inv, event_date) and inv:
            orphan = _create_orphan(
                db, inv, inzh, None, None, f"disposal:{event_date or 'unknown'}",
                animal_index, identifier_index,
            )
            add_animal(orphan)
            animals_created += 1
    db.flush()

    for animal in registry_animals:
        if animal and animal.mother_ref and not animal.mother_id:
            mother_ref = normalize_inzh(animal.mother_ref)
            mother = resolve_inzh(mother_ref) if mother_ref and mother_ref.startswith(("KZ", "T")) else None
            mother = mother or resolve_inv(animal.mother_ref, animal.birth_date)
            if mother and mother.id != animal.id:
                animal.mother_id = mother.id

    for row in _rows(parsed, "disposals"):
        event_date = _date(_value(row, "Дата"))
        inzh = normalize_inzh(_value(row, "ИНЖ"))
        inv = normalize_inv(_value(row, "Инв. №", "Инв №"))
        animal = resolve_inzh(inzh) or resolve_inv(inv, event_date)
        if animal and event_date:
            disposal_kind = _text(_value(row, "Вид выбытия"))
            reason = _text(_value(row, "Причина"))
            animal.status = _status(disposal_kind) if disposal_kind else animal.status
            for identifier in animal.identifiers:
                if identifier.kind == "inv" and identifier.value == inv:
                    identifier.valid_to = event_date
    db.flush()

    existing_keys = set(db.scalars(select(AnimalEvent.event_key)))
    seen = set(existing_keys)
    event_counts: dict[str, int] = {}
    inserted = 0
    unlinked = 0

    for row in _rows(parsed, "breedings"):
        event_date = _date(_value(row, "Дата"))
        animal = resolve_inv(_value(row, "Инв. №", "Инв №"), event_date)
        bull = _text(_value(row, "Бык"))
        tech = _text(_value(row, "Техник"))
        uzi_date = _date(_value(row, "Дата УЗИ"))
        uzi = _text(_value(row, "Результат УЗИ"))
        details = f"бык {bull or '—'}; {tech}".strip()
        if uzi_date:
            details += f"; УЗИ {uzi_date.isoformat()}: {uzi or 'результат не указан'}"
        else:
            details += "; УЗИ не проведено"
        payload = {
            "bull_raw": bull,
            "technician": tech,
            "method": _text(_value(row, "Как выявили готовность")),
            "sexed_semen": _text(_value(row, "Семя с заданным полом")),
            "uzi_date": uzi_date.isoformat() if uzi_date else None,
            "uzi_result": uzi,
        }
        added = _event(db, seen, animal, event_date, "breeding", "Осеменение", details, payload)
        inserted += int(added)
        event_counts["breedings"] = event_counts.get("breedings", 0) + int(added)
        unlinked += int(not animal or not event_date)

    for row in _rows(parsed, "calvings"):
        event_date = _date(_value(row, "Дата отёла", "Дата отела"))
        cow = resolve_inv(_value(row, "Инв. № коровы"), event_date)
        calf_inv = normalize_inv(_value(row, "Инв. № телёнка", "Инв. № теленка"))
        calf = resolve_inv(calf_inv, event_date)
        calf_sex = _sex(_value(row, "Пол телёнка", "Пол теленка"))
        weight = _number(_value(row, "Вес телёнка, кг", "Вес теленка, кг"))
        note = _text(_value(row, "Примечание"))
        lactation = _number(_value(row, "№ лактации", "Номер лактации"))
        flags = [label for label, marker in (
            ("двойня", "двойн"),
            ("телёнок не выжил", "не выжил"),
            ("задержание последа", "послед"),
        ) if marker in note.casefold()]
        details = "; ".join(part for part in (
            f"телёнок: {'тёлка' if calf_sex == 'F' else 'бычок' if calf_sex == 'M' else '—'}",
            f"{weight:g} кг" if weight is not None else "",
            ", ".join(flags),
        ) if part)
        if calf and cow and not calf.mother_id:
            calf.mother_id = cow.id
        payload = {
            "calf_id": calf.id if calf else None,
            "calf_inv": calf_inv,
            "calf_sex": calf_sex,
            "calf_weight_kg": weight,
            "lactation_no": int(lactation) if lactation is not None else None,
            "is_twin": "двойн" in note.casefold(),
            "calf_died": "не выжил" in note.casefold(),
            "retained_placenta": "послед" in note.casefold(),
            "note": note,
        }
        title = f"Отёл (лактация {int(lactation)})" if lactation and int(lactation) > 0 else "Отёл"
        added = _event(db, seen, cow, event_date, "calving", title, details, payload)
        inserted += int(added)
        event_counts["calvings"] = event_counts.get("calvings", 0) + int(added)
        unlinked += int(not cow or not event_date)

    db.flush()
    calving_dates: dict[str, list[tuple[date, int | None]]] = {}
    for event in db.scalars(select(AnimalEvent).where(AnimalEvent.kind == "calving")):
        calving_dates.setdefault(event.animal_id, []).append((event.event_date, event.payload.get("lactation_no")))
    for dates in calving_dates.values():
        dates.sort(key=lambda item: item[0])

    for row in _rows(parsed, "milk"):
        event_date = _date(_value(row, "Test date", "Дата"))
        animal = resolve_inv(_value(row, "Animal ID", "Инв. №"), event_date)
        milk_kg = _number(_value(row, "Milk (kg)", "Удой"))
        lactation_no = None
        if animal and event_date:
            eligible = [item for item in calving_dates.get(animal.id, []) if item[0] <= event_date]
            if eligible:
                lactation_no = eligible[-1][1] or len(eligible)
        quality_flag = milk_kg is None or milk_kg >= 99.9 or milk_kg < 3
        payload = {
            "milk_kg": milk_kg,
            "fat_pct": _number(_value(row, "Fat (%)")),
            "protein_pct": _number(_value(row, "Protein (%)")),
            "scc": _number(_value(row, "SCC (x1000/ml)")),
            "dim": _number(_value(row, "DIM")),
            "lactation_no": lactation_no,
            "quality_flag": quality_flag,
        }
        details = f"{milk_kg:g} кг" if milk_kg is not None else "удой не указан"
        added = _event(db, seen, animal, event_date, "milk", "Контрольная дойка", details, payload)
        inserted += int(added)
        event_counts["milk"] = event_counts.get("milk", 0) + int(added)
        unlinked += int(not animal or not event_date)

    for row in _rows(parsed, "medical"):
        event_date = _date(_value(row, "Дата"))
        raw_animal = _text(_value(row, "Животное"))
        leading_inv = re.match(r"^\s*(\d+)", raw_animal)
        animal = resolve_inv(leading_inv.group(1), event_date) if leading_inv else None
        if animal is None:
            animal = resolve_inzh(raw_animal)
        if animal is None and raw_animal:
            matches = resolve_name(raw_animal)
            if len(matches) == 1:
                animal = matches[0]
        disease = _text(_value(row, "Диагноз"))
        drug = _text(_value(row, "Препарат"))
        course = _number(_value(row, "Курс, дн."))
        withdrawal = _number(_value(row, "Ожидание по молоку, дн."))
        payload = {
            "disease": disease,
            "drug": drug,
            "dose": _text(_value(row, "Доза")),
            "method": _text(_value(row, "Способ введения")),
            "course_days": int(course) if course is not None else 0,
            "milk_withdrawal_days": int(withdrawal) if withdrawal is not None else 0,
            "vet": _text(_value(row, "Ветврач")),
        }
        details = "; ".join(part for part in (
            f"препарат {drug}" if drug else "",
            f"ожидание по молоку {int(withdrawal)} дн." if withdrawal else "",
        ) if part)
        title = f"Болезнь: {disease}" if disease else "Ветеринарная запись"
        added = _event(db, seen, animal, event_date, "medical", title, details, payload)
        inserted += int(added)
        event_counts["medical"] = event_counts.get("medical", 0) + int(added)
        unlinked += int(not animal or not event_date)

    for row in _rows(parsed, "vaccinations"):
        event_date = _date(_value(row, "Дата"))
        animal = resolve_inzh(_value(row, "ИНЖ"))
        measure = _text(_value(row, "Мероприятие"))
        result = _text(_value(row, "Результат"))
        is_test = bool(result) or any(word in measure.casefold() for word in ("туб", "бруцел", "лейкоз", "исслед"))
        kind = "test" if is_test else "vaccination"
        title = f"Исследование: {measure}" if is_test else f"Вакцинация: {measure}"
        details = f"результат: {result}" if result else _text(_value(row, "Препарат / метод"))
        payload = {
            "measure": measure,
            "drug_or_method": _text(_value(row, "Препарат / метод")),
            "series": _text(_value(row, "Серия")),
            "result_raw": result,
            "result": "positive" if result.casefold() in {"пол.", "пол", "положительно", "положительный"} else (
                "negative" if result else None
            ),
        }
        added = _event(db, seen, animal, event_date, kind, title, details, payload)
        inserted += int(added)
        event_counts["vaccinations"] = event_counts.get("vaccinations", 0) + int(added)
        unlinked += int(not animal or not event_date)

    for row in _rows(parsed, "movements"):
        event_date = _date(_value(row, "Дата"))
        animal = resolve_inv(_value(row, "Инв. №", "Инв №"), event_date)
        from_group = _text(_value(row, "Откуда"))
        to_group = _text(_value(row, "Куда"))
        reason = _text(_value(row, "Основание"))
        payload = {"from_group": from_group, "to_group": to_group, "reason": reason}
        details = f"{from_group or '—'} → {to_group or '—'}" + (f" ({reason})" if reason else "")
        added = _event(db, seen, animal, event_date, "movement", "Перевод в группу", details, payload)
        inserted += int(added)
        event_counts["movements"] = event_counts.get("movements", 0) + int(added)
        if animal and to_group:
            animal.group_name = to_group
        unlinked += int(not animal or not event_date)

    for row in _rows(parsed, "disposals"):
        event_date = _date(_value(row, "Дата"))
        inzh = normalize_inzh(_value(row, "ИНЖ"))
        inv = normalize_inv(_value(row, "Инв. №", "Инв №"))
        animal = resolve_inzh(inzh) or resolve_inv(inv, event_date)
        kind_raw = _text(_value(row, "Вид выбытия"))
        reason = _text(_value(row, "Причина"))
        live_weight = _number(_value(row, "Живой вес, кг"))
        act_no = _text(_value(row, "Акт №"))
        status = _status(kind_raw)
        title = f"Выбытие: {_display_status(status)}"
        details = "; ".join(part for part in (
            reason,
            f"живой вес {live_weight:g} кг" if live_weight is not None else "",
            f"акт {act_no}" if act_no else "",
        ) if part)
        payload = {"kind": status, "reason": reason, "live_weight_kg": live_weight, "act_no": act_no}
        added = _event(db, seen, animal, event_date, "disposal", title, details, payload)
        inserted += int(added)
        event_counts["disposals"] = event_counts.get("disposals", 0) + int(added)
        unlinked += int(not animal or not event_date)

    stats = {
        "animals_created": animals_created,
        "events_inserted": inserted,
        "events_skipped_existing": {},
        "events": event_counts,
        "unlinked_rows": unlinked,
    }
    db.add(ImportHistory(
        content_hash=digest,
        filename=filename[:255],
        status="committed",
        finished_at=datetime.now(timezone.utc),
        stats=stats,
    ))
    db.flush()
    return {"stats": stats, "already_imported_as": None}
