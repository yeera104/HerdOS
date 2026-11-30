"""Стадо и цифровой паспорт: сводка, поиск, паспорт животного с лентой событий."""
import uuid
from collections import defaultdict
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ..db import get_db
from ..deps import require
from ..models import (Animal, AnimalIdentifier, Breed, Breeding, Bull, Calving, Disposal, Group, ImportHistory,
                      MedicalRecord, MilkYield, Movement, User, Vaccination)

router = APIRouter(prefix="/api", tags=["herd"])

STATUS_RU = {"in_herd": "В стаде", "sold": "Продан", "culled": "Выбракован", "dead": "Пал", "left": "Выбыл"}
DISPOSAL_RU = {"sale": "Продажа", "cull_sale": "Выбраковка (продажа)", "forced_cull": "Вынужденная выбраковка",
               "breeding_sale": "Продажа на племя", "death": "Гибель"}
UZI_RU = {"pregnant": "стельная", "open": "яловая"}
RESULT_RU = {"negative": "отрицательный", "positive": "ПОЛОЖИТЕЛЬНЫЙ"}
REASONS = {
    "no_inzh": "Нет ИНЖ",
    "no_mother": "Не указана мать (собственное воспроизводство)",
    "no_calving": "Дойная корова: в журнале нет отёлов",
    "no_milk": "Дойная корова: нет контрольных дойк",
    "no_vet": "Нет ветеринарных мероприятий",
}


def _brief(a: Animal, group: str | None) -> dict:
    return {"id": str(a.id), "inzh": a.inzh, "inv_no": a.inv_no, "name": a.name, "sex": a.sex,
            "birth_date": a.birth_date, "group": group, "status": a.status, "status_ru": STATUS_RU.get(a.status, a.status)}


def _incomplete(db: Session, only: uuid.UUID | None = None) -> dict:
    """Правила неполной истории (только по фактическим данным). Возвращает {animal_id: [коды причин]}."""
    q = select(Animal.id, Animal.inzh, Animal.origin_type, Animal.mother_id, Animal.group_id).where(Animal.status == "in_herd")
    if only:
        q = select(Animal.id, Animal.inzh, Animal.origin_type, Animal.mother_id, Animal.group_id).where(Animal.id == only)
    milking = set(db.scalars(select(Group.id).where(Group.is_milking.is_(True))))
    has_calving = set(db.scalars(select(Calving.cow_id).distinct()))
    has_milk = set(db.scalars(select(MilkYield.animal_id).distinct()))
    has_vet = set(db.scalars(select(Vaccination.animal_id).distinct()))
    out = {}
    for aid, inzh, origin, mother, gid in db.execute(q):
        r = []
        if not inzh:
            r.append("no_inzh")
        if origin == "own" and mother is None:
            r.append("no_mother")
        if gid in milking and aid not in has_calving:
            r.append("no_calving")
        if gid in milking and aid not in has_milk:
            r.append("no_milk")
        if aid not in has_vet:
            r.append("no_vet")
        if r:
            out[aid] = r
    return out


@router.get("/herd/summary")
def summary(_: User = Depends(require("animals:read")), db: Session = Depends(get_db)):
    by_status = {s: n for s, n in db.execute(select(Animal.status, func.count()).group_by(Animal.status))}
    groups = db.execute(
        select(Group.name, func.count(Animal.id)).join(Animal, Animal.group_id == Group.id)
        .where(Animal.status == "in_herd").group_by(Group.id, Group.name, Group.sort_order).order_by(Group.sort_order)).all()
    inc = _incomplete(db)
    reasons = defaultdict(int)
    for rs in inc.values():
        for r in rs:
            reasons[r] += 1
    last = db.scalar(select(ImportHistory).where(ImportHistory.status == "committed").order_by(ImportHistory.id.desc()))
    # молоко под ожиданием: дата лечения + курс + ожидание по молоку >= последней даты в данных
    ref = db.scalar(select(func.max(MedicalRecord.event_date)))
    withdrawal = []
    if ref:
        rows = db.execute(select(MedicalRecord, Animal).join(Animal, Animal.id == MedicalRecord.animal_id)
                          .where(MedicalRecord.milk_withdrawal_days > 0, MedicalRecord.event_date >= ref - timedelta(days=40),
                                 Animal.status == "in_herd")).all()
        for m, a in rows:
            end = m.event_date + timedelta(days=(m.course_days or 0) + m.milk_withdrawal_days)
            if end >= ref:
                withdrawal.append({"id": str(a.id), "inzh": a.inzh, "inv_no": a.inv_no, "name": a.name,
                                   "disease": m.disease, "drug": m.drug, "treated": m.event_date, "until": end})
        withdrawal.sort(key=lambda x: x["until"])
    return {
        "total_animals": sum(by_status.values()), "in_herd": by_status.get("in_herd", 0),
        "by_status": {STATUS_RU.get(k, k): v for k, v in by_status.items()},
        "groups": [{"name": n, "count": c} for n, c in groups],
        "incomplete_total": len(inc), "incomplete_reasons": [{"code": k, "title": REASONS[k], "count": v} for k, v in reasons.items()],
        "last_import": None if last is None else {"id": last.id, "filename": last.filename, "finished_at": last.finished_at},
        "milk_withdrawal": {"as_of": ref, "items": withdrawal},
    }


@router.get("/herd/incomplete")
def incomplete_list(reason: str | None = None, limit: int = Query(200, ge=1, le=1000),
                    _: User = Depends(require("animals:read")), db: Session = Depends(get_db)):
    inc = _incomplete(db)
    ids = [i for i, rs in inc.items() if reason is None or reason in rs][:limit]
    if not ids:
        return []
    rows = db.execute(select(Animal, Group.name).outerjoin(Group, Group.id == Animal.group_id).where(Animal.id.in_(ids))).all()
    return [{**_brief(a, g), "reasons": [REASONS[r] for r in inc[a.id]]} for a, g in rows]


@router.get("/animals")
def search(q: str = "", status: str | None = None, group: str | None = None, limit: int = Query(50, ge=1, le=200),
           offset: int = Query(0, ge=0), _: User = Depends(require("animals:read")), db: Session = Depends(get_db)):
    stmt = select(Animal, Group.name).outerjoin(Group, Group.id == Animal.group_id)
    cnt = select(func.count(Animal.id)).outerjoin(Group, Group.id == Animal.group_id)
    q = q.strip()
    conds = []
    if q:
        conds = [Animal.inzh.ilike(f"%{q}%"), Animal.name.ilike(f"%{q}%")]
        if q.isdigit():
            conds.append(Animal.inv_no == int(q))
            conds.append(Animal.id.in_(select(AnimalIdentifier.animal_id).where(
                AnimalIdentifier.kind == "inv", AnimalIdentifier.value == q)))
    if conds:
        stmt, cnt = stmt.where(or_(*conds)), cnt.where(or_(*conds))
    if status:
        stmt, cnt = stmt.where(Animal.status == status), cnt.where(Animal.status == status)
    if group:
        stmt, cnt = stmt.where(Group.name == group), cnt.where(Group.name == group)
    rows = db.execute(stmt.order_by((Animal.status != "in_herd"), Animal.inv_no, Animal.birth_date.desc())
                      .limit(limit).offset(offset)).all()
    return {"total": db.scalar(cnt), "items": [_brief(a, g) for a, g in rows]}


@router.get("/animals/{animal_id}/passport")
def passport(animal_id: uuid.UUID, _: User = Depends(require("animals:read")), db: Session = Depends(get_db)):
    a = db.get(Animal, animal_id)
    if a is None:
        raise HTTPException(404, "Животное не найдено")
    group = db.get(Group, a.group_id).name if a.group_id else None
    breed = db.get(Breed, a.breed_id).name if a.breed_id else None
    mother = db.get(Animal, a.mother_id) if a.mother_id else None
    bull = db.get(Bull, a.father_bull_id) if a.father_bull_id else None
    gname = {g.id: g.name for g in db.scalars(select(Group))}
    idents = [{"kind": i.kind, "value": i.value, "from": i.valid_from, "to": i.valid_to}
              for i in db.scalars(select(AnimalIdentifier).where(AnimalIdentifier.animal_id == a.id, AnimalIdentifier.kind != "key"))]

    breedings = db.scalars(select(Breeding).where(Breeding.animal_id == a.id).order_by(Breeding.event_date)).all()
    calvings = db.scalars(select(Calving).where(Calving.cow_id == a.id).order_by(Calving.event_date)).all()
    born = db.scalar(select(Calving).where(Calving.calf_id == a.id))
    milk = db.scalars(select(MilkYield).where(MilkYield.animal_id == a.id).order_by(MilkYield.test_date)).all()
    meds = db.scalars(select(MedicalRecord).where(MedicalRecord.animal_id == a.id).order_by(MedicalRecord.event_date)).all()
    vacs = db.scalars(select(Vaccination).where(Vaccination.animal_id == a.id).order_by(Vaccination.event_date)).all()
    moves = db.scalars(select(Movement).where(Movement.animal_id == a.id).order_by(Movement.event_date)).all()
    disp = db.scalar(select(Disposal).where(Disposal.animal_id == a.id))
    offspring = db.execute(select(Animal.id, Animal.inzh, Animal.inv_no, Animal.sex, Animal.birth_date)
                           .where(Animal.mother_id == a.id).order_by(Animal.birth_date)).all()

    # удои по лактациям (значения-маркеры ошибок не учитываются)
    lact: dict = defaultdict(list)
    for m in milk:
        lact[m.lactation_no].append(m)
    lactations = []
    for n, ms in sorted(lact.items(), key=lambda kv: (kv[0] is None, kv[0] or 0)):
        good = [m.milk_kg for m in ms if m.milk_kg is not None and not m.quality_flag]
        lactations.append({"lactation": n, "tests": len(ms), "first": ms[0].test_date, "last": ms[-1].test_date,
                           "avg_kg": round(sum(good) / len(good), 1) if good else None, "max_kg": max(good) if good else None})

    tl = []

    def add(d, kind, title, details=None, link=None):
        if d:
            tl.append({"date": d, "type": kind, "title": title, "details": details or "", "link": link})

    if a.birth_date:
        d = f"Мать: {mother.inzh or mother.inv_no}" if mother else ""
        if born and born.calf_weight_kg:
            d += f"{'; ' if d else ''}вес {born.calf_weight_kg:g} кг"
        add(a.birth_date, "birth", "Рождение", d, str(mother.id) if mother else None)
    add(a.arrival_date, "arrival", "Поступление на комплекс", a.origin_detail or "")
    for b in breedings:
        u = f"; УЗИ {b.uzi_date}: {UZI_RU.get(b.uzi_result, b.uzi_result)}" if b.uzi_result else "; УЗИ не проведено"
        add(b.event_date, "breeding", "Осеменение", f"бык {b.bull_raw or '—'}; {b.technician or ''}{u}")
    for c in calvings:
        flags = ", ".join(x for x, f in (("двойня", c.is_twin), ("телёнок не выжил", c.calf_died), ("задержание последа", c.retained_placenta)) if f)
        add(c.event_date, "calving", f"Отёл{f' (лактация {c.lactation_no})' if c.lactation_no else ''}",
            "; ".join(x for x in (f"телёнок: {'тёлка' if c.calf_sex == 'F' else 'бычок' if c.calf_sex == 'M' else '—'}",
                                  f"{c.calf_weight_kg:g} кг" if c.calf_weight_kg else "", flags) if x), str(c.calf_id) if c.calf_id else None)
    for l in lactations:
        add(l["first"], "milk", f"Удои: лактация {l['lactation'] or 'не определена'}",
            f"{l['tests']} контрольных дойк, средний удой {l['avg_kg']} кг, максимум {l['max_kg']} кг" if l["avg_kg"] else f"{l['tests']} контрольных дойк")
    for m in meds:
        extra = f"препарат {m.drug}" if m.drug else ""
        if m.milk_withdrawal_days:
            extra += f"; ожидание по молоку {m.milk_withdrawal_days} дн."
        add(m.event_date, "medical", f"Болезнь: {m.disease}{f' ({m.qualifier})' if m.qualifier else ''}{f', {m.quarter}' if m.quarter else ''}", extra)
    for v in vacs:
        if v.kind == "vaccination":
            add(v.event_date, "vaccination", f"Вакцинация: {v.measure}", f"{v.drug_or_method or ''} {('серия ' + v.series) if v.series else ''}".strip())
        else:
            add(v.event_date, "test", f"Исследование: {v.measure}", f"результат: {RESULT_RU.get(v.result, v.result_raw or 'не указан')}")
    for m in moves:
        add(m.event_date, "movement", "Перевод в группу", f"{gname.get(m.from_group_id, '—')} → {gname.get(m.to_group_id, '—')}" + (f" ({m.reason})" if m.reason else ""))
    if disp:
        add(disp.event_date, "disposal", f"Выбытие: {DISPOSAL_RU.get(disp.kind, disp.kind)}",
            "; ".join(x for x in (disp.reason, f"живой вес {disp.live_weight_kg:g} кг" if disp.live_weight_kg else "", f"акт {disp.act_no}" if disp.act_no else "") if x))
    order = {"birth": 0, "arrival": 1}
    tl.sort(key=lambda t: (t["date"], order.get(t["type"], 5)))

    inc = _incomplete(db, a.id).get(a.id, []) if a.status == "in_herd" else []
    return {
        "animal": {**_brief(a, group), "breed": breed, "origin": a.origin_type, "origin_detail": a.origin_detail,
                   "foreign_no": a.foreign_no, "arrival_date": a.arrival_date, "note": a.note},
        "mother": None if not mother else {"id": str(mother.id), "inzh": mother.inzh, "inv_no": mother.inv_no, "name": mother.name},
        "father": None if not bull else {"code": bull.code, "name": bull.name}, "father_raw": a.father_ref_raw,
        "identifiers": idents,
        "offspring": [{"id": str(i), "inzh": z, "inv_no": n, "sex": s, "birth_date": b} for i, z, n, s, b in offspring],
        "lactations": lactations, "timeline": tl,
        "counts": {"breedings": len(breedings), "calvings": len(calvings), "milk_tests": len(milk),
                   "medical": len(meds), "vaccinations": len(vacs), "movements": len(moves)},
        "incomplete": [REASONS[r] for r in inc],
    }
