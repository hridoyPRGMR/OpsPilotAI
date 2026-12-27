from opspilot_ai_engine.contracts import ColumnInfo, Relationship, TableInfo
from opspilot_ai_engine.dialects.postgres import PostgresDialect
from opspilot_ai_engine.schema_catalog import build_graph, build_semantic_document


def _col(name: str, pk: bool = False, fk: bool = False) -> ColumnInfo:
    return ColumnInfo(
        name=name, data_type="integer", is_nullable=False, is_primary_key=pk, is_foreign_key=fk
    )


TABLES = [
    TableInfo(table_name="film", columns=[_col("film_id", pk=True), _col("language_id", fk=True)]),
    TableInfo(table_name="language", columns=[_col("language_id", pk=True)]),
    TableInfo(table_name="categories", columns=[_col("category_pk", pk=True)]),
    TableInfo(table_name="film_category", columns=[_col("film_id"), _col("category_id")]),
]
FKS = [
    Relationship(
        from_table="film", from_column="language_id", to_table="language", to_column="language_id"
    )
]


def test_graph_has_explicit_edges_both_directions() -> None:
    graph = build_graph(TABLES, FKS)
    assert any(r.to_table == "language" for r in graph["film"])
    assert any(r.to_table == "film" for r in graph["language"])


def test_graph_infers_id_columns_including_ies_plural() -> None:
    graph = build_graph(TABLES, FKS)
    inferred = {(r.to_table, r.to_column) for r in graph["film_category"] if r.is_inferred}
    assert ("film", "film_id") in inferred
    assert ("categories", "category_pk") in inferred  # category_id -> categories via PK name


def test_graph_does_not_duplicate_explicit_fk_as_inferred() -> None:
    graph = build_graph(TABLES, FKS)
    film_to_language = [r for r in graph["film"] if r.to_table == "language"]
    assert len(film_to_language) == 1
    assert not film_to_language[0].is_inferred


def test_semantic_document_contains_columns_relationships_keywords() -> None:
    graph = build_graph(TABLES, FKS)
    doc = build_semantic_document(TABLES[0], graph)
    assert doc.startswith("Table: film")
    assert "  - film_id (integer) (primary key, not null)" in doc
    assert "film.language_id -> language.language_id" in doc
    assert "Business Keywords:" in doc and "language" in doc


def test_quote_ident_quotes_mixed_case_and_reserved_words():
    quote_ident = PostgresDialect("postgresql://never-used/none").quote_ident

    assert quote_ident("bookings") == "bookings"
    assert quote_ident("Bookings") == '"Bookings"'
    assert quote_ident("UserId") == '"UserId"'
    assert quote_ident("user") == '"user"'
    assert quote_ident('we"ird') == '"we""ird"'


# ── Join-path bridges ─────────────────────────────────────────────────────────


def _chain_graph() -> dict:
    from opspilot_ai_engine.contracts import ColumnInfo, Relationship, TableInfo
    from opspilot_ai_engine.schema_catalog import build_graph

    names = ["customer", "address", "city", "country", "payment", "film", "store"]
    tables = [
        TableInfo(
            table_name=n, columns=[ColumnInfo(name=f"{n}_id", data_type="int", is_primary_key=True)]
        )
        for n in names
    ]
    fks = [
        Relationship(
            from_table="customer",
            from_column="address_id",
            to_table="address",
            to_column="address_id",
        ),
        Relationship(
            from_table="address", from_column="city_id", to_table="city", to_column="city_id"
        ),
        Relationship(
            from_table="city", from_column="country_id", to_table="country", to_column="country_id"
        ),
        Relationship(
            from_table="payment",
            from_column="customer_id",
            to_table="customer",
            to_column="customer_id",
        ),
    ]
    return build_graph(tables, fks)


def test_bridge_tables_finds_the_tables_between_two_anchors() -> None:
    from opspilot_ai_engine.schema_catalog import bridge_tables

    assert bridge_tables(["customer", "country"], _chain_graph()) == ["address", "city"]
    # four foreign keys apart: out of reach by default, reachable when allowed to look further
    assert bridge_tables(["payment", "country"], _chain_graph()) == []
    assert bridge_tables(["payment", "country"], _chain_graph(), max_hops=4) == [
        "address",
        "city",
        "customer",
    ]


def test_bridge_tables_ignores_adjacent_unrelated_and_too_distant_tables() -> None:
    from opspilot_ai_engine.schema_catalog import bridge_tables

    graph = _chain_graph()
    assert bridge_tables(["customer", "address"], graph) == []  # already adjacent
    assert bridge_tables(["customer", "film"], graph) == []  # no path at all
    assert bridge_tables(["payment", "country"], graph, max_hops=2) == []  # too far
    assert bridge_tables(["customer", "country"], graph, limit=1) == ["address"]
    assert bridge_tables(["customer"], graph) == []


def test_bridge_tables_respects_the_allowed_set() -> None:
    from opspilot_ai_engine.schema_catalog import bridge_tables

    assert (
        bridge_tables(
            ["customer", "country"], _chain_graph(), allowed={"customer", "country", "city"}
        )
        == []
    )


def test_retriever_appends_bridges_after_the_similarity_results() -> None:
    import asyncio

    from opspilot_ai_engine.contracts import SchemaMatch
    from opspilot_ai_engine.retrieval import SchemaRetriever
    from opspilot_ai_engine.schema_catalog import SchemaSnapshot

    graph = _chain_graph()
    tables = [t for t in graph]  # names only matter for documents below

    class Catalog:
        async def snapshot(self) -> SchemaSnapshot:
            from opspilot_ai_engine.contracts import ColumnInfo, TableInfo

            infos = [
                TableInfo(table_name=n, columns=[ColumnInfo(name="id", data_type="int")])
                for n in tables
            ]
            return SchemaSnapshot(infos, [], graph)

    class Embedder:
        async def embed_one(self, text: str) -> list[float]:
            return [0.0]

    class Store:
        async def is_empty(self):
            return False

        async def search(self, vector, top_k, tables=None):
            return [
                SchemaMatch(table_name=n, schema_text=n, score=s)
                for n, s in (("customer", 0.9), ("country", 0.8))
            ]

    retriever = SchemaRetriever(Catalog(), Embedder(), Store(), bridges=3)  # type: ignore[arg-type]

    async def scenario() -> None:
        names = [m.table_name for m in await retriever.retrieve("customers from India", 2)]
        assert names == ["customer", "country", "address", "city"]
        assert "Table: address" in (await retriever.retrieve("x", 2))[2].schema_text
        # A carried-over table joins the results, and takes part in finding the bridges; one outside the
        # caller's list does not.
        carried = await retriever.retrieve("x", 2, bridges=0, include=["payment", "nope"])
        assert [m.table_name for m in carried][2:] == ["payment"]
        limited = await retriever.retrieve("x", 2, {"customer", "country"}, bridges=0, include=["payment"])
        assert "payment" not in [m.table_name for m in limited]
        assert [m.table_name for m in await retriever.retrieve("x", 2, bridges=0)] == [
            "customer",
            "country",
        ]

    asyncio.run(scenario())


def test_value_hints_describe_code_columns_but_not_keys_pii_or_partial_lists() -> None:
    from opspilot_ai_engine.contracts import ColumnInfo, TableInfo
    from opspilot_ai_engine.schema_catalog import apply_value_hints, build_semantic_document

    table = TableInfo(
        table_name="Bookings",
        columns=[
            ColumnInfo(name="Id", data_type="uuid", is_primary_key=True),
            ColumnInfo(name="Status", data_type="integer"),
            ColumnInfo(name="Phone", data_type="text"),
            ColumnInfo(name="Note", data_type="text"),
            ColumnInfo(name="UserId", data_type="integer", is_foreign_key=True),
            ColumnInfo(name="Kind", data_type="text"),
        ],
    )
    stats = [
        ("Bookings", "Status", ["0", "1", "2"], [0.5, 0.3, 0.2]),
        ("Bookings", "Phone", ["a", "b"], [0.5, 0.5]),  # personal data by name
        ("Bookings", "Note", ["x", "y"], [0.2, 0.1]),  # the list does not cover the rows
        ("Bookings", "UserId", ["1", "2"], [0.5, 0.5]),  # a key
        ("Bookings", "Kind", ["a@b.com", "c"], [0.5, 0.5]),  # looks like an address
    ]
    apply_value_hints([table], stats, ["*phone*"], PostgresDialect.code_types)
    by = {c.name: c.values for c in table.columns}
    assert by["Status"] == ["0 (50%)", "1 (30%)", "2 (20%)"]
    assert by["Phone"] == by["Note"] == by["UserId"] == by["Kind"] == []
    doc = build_semantic_document(table, {})
    assert '"Status" (integer) -- values: 0 (50%), 1 (30%), 2 (20%)' in doc


def test_secret_columns_are_hidden_from_the_schema_and_the_guard_for_every_client() -> None:
    from opspilot_ai_engine.schema_policy import (
        DEFAULT_SECRET_COLUMNS,
        SchemaNotes,
        SchemaVisibility,
        split_csv,
    )

    tables = [
        TableInfo(
            table_name="Users",
            columns=[_col("Id", pk=True), _col("Email"), _col("PasswordHash"), _col("RefreshToken"), _col("Name")],
        )
    ]
    visibility = SchemaVisibility.build([], [], SchemaNotes(), split_csv(DEFAULT_SECRET_COLUMNS))
    visible, _ = visibility.apply(tables, [])
    names = [c.name for c in visible[0].columns]
    assert names == ["Id", "Email", "Name"]  # Email is personal data (masked per client), not a secret
    assert visibility.hidden_for(["Users"]) == {"Users": frozenset({"passwordhash", "refreshtoken"})}


def test_no_secret_patterns_means_nothing_extra_is_hidden() -> None:
    from opspilot_ai_engine.schema_policy import SchemaNotes, SchemaVisibility

    tables = [TableInfo(table_name="Users", columns=[_col("Id"), _col("PasswordHash")])]
    visibility = SchemaVisibility.build([], [], SchemaNotes(), [])
    visible, _ = visibility.apply(tables, [])
    assert len(visible[0].columns) == 2
    assert visibility.hidden_for(["Users"]) == {}
