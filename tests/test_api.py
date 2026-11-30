import io
import os
import tempfile
import uuid
from datetime import date
from pathlib import Path

from openpyxl import Workbook
from fastapi.testclient import TestClient

TEST_DB = Path(tempfile.gettempdir()) / f"herdos-test-{uuid.uuid4().hex}.sqlite3"
os.environ["HERDOS_DATABASE_URL"] = f"sqlite:///{TEST_DB.as_posix()}"
os.environ["HERDOS_ADMIN_USERNAME"] = "manager"
os.environ["HERDOS_ADMIN_PASSWORD"] = "test-password-only"
os.environ["HERDOS_ADMIN_ROLE"] = "manager"
os.environ["HERDOS_JWT_SECRET"] = "test-secret-value-that-is-at-least-32-chars"

from api.database import engine
from api.importer import _make_resolvers
from api.main import app
from api.models import Animal, AnimalIdentifier


def _workbook_bytes() -> bytes:
    workbook = Workbook()
    description = workbook.active
    description.title = "Описание"
    description.append(["Лист", "Что содержит", "Кто ведёт"])

    registry = workbook.create_sheet("Реестр")
    registry.append([
        "Инв. №", "ИНЖ", "Кличка", "Пол", "Порода", "Дата рождения", "Мать", "Отец",
        "Происхождение", "Номер страны происхождения", "Дата поступления", "Группа", "Статус", "Примечание",
    ])
    registry.append([1001, "KZT111111111", "Корова", "корова", "Голштинская", date(2020, 1, 1), None, "Бык",
                     "покупка", None, date(2020, 1, 1), "Дойное 1", "в стаде", None])
    registry.append([1002, "KZT222222222", "Тёлка", "тёлочка", "Голштинская", date(2024, 1, 1), 1001, "Бык",
                     "собственное воспроизводство", None, None, "Тёлки 6-12 мес", "в стаде", None])

    breedings = workbook.create_sheet("Осеменения")
    breedings.append(["Дата", "Инв. №", "Бык", "Семя с заданным полом", "Техник", "Как выявили готовность", "Дата УЗИ", "Результат УЗИ"])
    breedings.append([date(2023, 3, 1), 1001, "Бык", None, "Техник", "наблюдение", date(2023, 4, 5), "стельная"])

    calvings = workbook.create_sheet("Отёлы")
    calvings.append(["Дата отёла", "Инв. № коровы", "№ лактации", "Ход отёла", "Пол телёнка", "Вес телёнка, кг", "Инв. № телёнка", "Примечание"])
    calvings.append([date(2024, 1, 1), 1001, 1, None, "тёлочка", 36, 1002, None])

    milk = workbook.create_sheet("Контрольные дойки")
    milk.append(["Animal ID", "Test date", "Milk (kg)", "Fat (%)", "Protein (%)", "SCC (x1000/ml)", "DIM"])
    milk.append([1001, date(2024, 2, 1), "23,3", 3.8, 3.2, 100, 31])

    medical = workbook.create_sheet("Ветжурнал")
    medical.append(["Дата", "Животное", "Диагноз", "Препарат", "Доза", "Способ введения", "Курс, дн.", "Ожидание по молоку, дн.", "Ветврач"])
    medical.append([date(2024, 2, 2), "1001 Корова", "Мастит", "Препарат", "1 доза", "инъекция", 2, 1, "Врач"])

    vaccination = workbook.create_sheet("Ветмероприятия")
    vaccination.append(["Дата", "ИНЖ", "Мероприятие", "Препарат / метод", "Серия", "Результат"])
    vaccination.append([date(2024, 2, 3), "KZT111111111", "Вакцинация", "Метод", "A1", None])

    movements = workbook.create_sheet("Перемещения")
    movements.append(["Дата", "Инв. №", "Откуда", "Куда", "Основание"])
    movements.append([date(2024, 2, 4), 1001, "Сухостой", "Дойное 1", "по удою"])

    disposals = workbook.create_sheet("Выбытие")
    disposals.append(["Дата", "ИНЖ", "Инв. №", "Вид выбытия", "Причина", "Живой вес, кг", "Акт №"])

    bulls = workbook.create_sheet("Быки")
    bulls.append(["Код", "Кличка", "Порода", "Поставщик", "Страна"])
    bulls.append(["B1", "Бык", "Голштинская", "Поставщик", "Казахстан"])

    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


def test_login_import_summary_and_passport():
    with TestClient(app) as client:
        assert client.get("/api/health").json() == {"status": "ok"}
        assert client.get("/api/herd/summary").status_code == 401

        login = client.post(
            "/api/auth/login",
            data={"username": "manager", "password": "test-password-only"},
        )
        assert login.status_code == 200
        token = login.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}

        content = _workbook_bytes()
        upload = {"file": ("sample.xlsx", content, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}
        preview = client.post("/api/import/preview", headers=headers, files=upload)
        assert preview.status_code == 200
        assert preview.json()["can_commit"] is True
        assert preview.json()["stats"]["animals_total"] == 2

        first_import = client.post("/api/import/commit", headers=headers, files=upload)
        assert first_import.status_code == 200
        assert first_import.json()["stats"]["animals_created"] == 2
        assert first_import.json()["stats"]["events_inserted"] >= 5

        summary = client.get("/api/herd/summary", headers=headers)
        assert summary.status_code == 200
        assert summary.json()["in_herd"] == 2
        assert summary.json()["milk_withdrawal"]["items"][0]["inzh"] == "KZT111111111"

        results = client.get("/api/animals?q=KZT222222222", headers=headers).json()
        assert results["total"] == 1
        animal_id = results["items"][0]["id"]
        passport = client.get(f"/api/animals/{animal_id}/passport", headers=headers)
        assert passport.status_code == 200
        assert passport.json()["mother"]["inzh"] == "KZT111111111"
        assert passport.json()["timeline"][0]["type"] == "birth"

        second_import = client.post("/api/import/commit", headers=headers, files=upload)
        assert second_import.status_code == 200
        assert second_import.json()["already_imported_as"] == "sample.xlsx"

    engine.dispose()
    TEST_DB.unlink(missing_ok=True)


def test_inventory_number_resolution_respects_identifier_dates():
    former = Animal(
        id="former",
        identity_key="former",
        inv_no="420",
        status="sold",
        identifiers=[
            AnimalIdentifier(
                kind="inv",
                value="420",
                valid_from=date(2018, 1, 1),
                valid_to=date(2021, 12, 31),
            )
        ],
    )
    current = Animal(
        id="current",
        identity_key="current",
        inv_no="420",
        status="in_herd",
        identifiers=[
            AnimalIdentifier(kind="inv", value="420", valid_from=date(2022, 1, 1))
        ],
    )
    _, resolve_inv, _, _ = _make_resolvers([former, current])

    assert resolve_inv("420", date(2020, 6, 1)) is former
    assert resolve_inv("420", date(2023, 6, 1)) is current
    assert resolve_inv("420", date(2017, 6, 1)) is None


def test_public_demo_roles_have_separate_permissions():
    with TestClient(app) as client:
        assert client.post("/api/import/preview", files={
            "file": ("sample.xlsx", _workbook_bytes(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        }).status_code == 401

        master = client.post("/api/auth/demo/master")
        assert master.status_code == 200
        master_headers = {"Authorization": f"Bearer {master.json()['access_token']}"}
        assert master.json()["permissions"] == ["animals:read"]
        assert client.get("/api/herd/summary", headers=master_headers).status_code == 200
        assert client.get("/api/import/history", headers=master_headers).status_code == 403
        upload = {
            "file": ("sample.xlsx", _workbook_bytes(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        }
        assert client.post("/api/import/preview", headers=master_headers, files=upload).status_code == 403

        admin = client.post("/api/auth/demo/admin")
        assert admin.status_code == 200
        admin_headers = {"Authorization": f"Bearer {admin.json()['access_token']}"}
        assert "animals:read" in admin.json()["permissions"]
        assert "imports:read" in admin.json()["permissions"]
        assert "import:run" in admin.json()["permissions"]
        assert client.get("/api/import/history", headers=admin_headers).status_code == 200
        preview = client.post("/api/import/preview", headers=admin_headers, files=upload)
        assert preview.status_code == 200
        assert preview.json()["can_commit"] is True
        assert preview.json()["stats"]["animals_total"] == 2
        imported = client.post("/api/import/commit", headers=admin_headers, files=upload)
        assert imported.status_code == 200
        assert imported.json()["stats"]["animals_created"] == 2
        assert client.post("/api/auth/demo/manager").status_code == 404

    engine.dispose()
    TEST_DB.unlink(missing_ok=True)
