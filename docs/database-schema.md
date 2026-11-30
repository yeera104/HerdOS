# Схема базы данных

ORM-модели объявлены в `api/models.py`. PostgreSQL и SQLite используют одну схему, создаваемую SQLAlchemy при запуске API.

```mermaid
erDiagram
    ANIMALS ||--o{ ANIMAL_IDENTIFIERS : "has identifiers"
    ANIMALS ||--o{ ANIMAL_EVENTS : "has events"
    ANIMALS ||--o{ ANIMALS : "mother_id"

    ANIMALS {
        string id PK
        string identity_key UK
        string inzh
        string inv_no
        string name
        string sex
        string breed
        date birth_date
        string mother_id FK
        string mother_ref
        string father_raw
        string origin_type
        string origin_detail
        string foreign_no
        date arrival_date
        string group_name
        string status
        string note
        json raw_data
    }

    ANIMAL_IDENTIFIERS {
        int id PK
        string animal_id FK
        string kind
        string value
        date valid_from
        date valid_to
    }

    ANIMAL_EVENTS {
        int id PK
        string animal_id FK
        date event_date
        string kind
        string title
        text details
        json payload
        string event_key UK
    }

    IMPORT_HISTORY {
        int id PK
        string content_hash UK
        string filename
        string status
        datetime started_at
        datetime finished_at
        json stats
    }
```

## Таблицы и связи

### `animals`

Главная карточка животного. `identity_key` уникально идентифицирует запись при повторном импорте; ИНЖ и инвентарный номер хранятся также в `animal_identifiers`, чтобы учитывать смену номера. `mother_id` — необязательная ссылка на другую строку этой же таблицы. `raw_data` сохраняет исходные поля строки реестра.

### `animal_identifiers`

История внешних идентификаторов животного: `kind` отличает ИНЖ от инвентарного номера, `value` хранит само значение, `valid_from` и `valid_to` — период его действия. Одна и та же пара типа и значения не дублируется для одного животного.

### `animal_events`

Единая лента осеменений, отёлов, контрольных доек, ветеринарных записей, мероприятий, перемещений и выбытия. `payload` хранит типизированные дополнительные данные события в JSON. Уникальный `event_key` предотвращает повторную вставку одного события.

### `import_history`

Результат каждой загрузки. Уникальный SHA-256 `content_hash` позволяет распознать уже загруженную книгу; `stats` хранит число созданных карточек и обработанных событий. Эта таблица не связана внешним ключом с животными.

## Индексы и ограничения

- `animals.identity_key` и `animals.inzh` индексированы; индексированы также `inv_no`, `group_name` и `status`.
- Для `animal_identifiers` есть индекс по `(kind, value)` и уникальное ограничение `(animal_id, kind, value)`.
- Для `animal_events` есть индексы по `animal_id`, `event_date`, `kind` и составной `(animal_id, event_date)`.
- `animal_events.event_key` и `import_history.content_hash` уникальны.
