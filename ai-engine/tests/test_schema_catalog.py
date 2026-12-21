from opspilot_ai_engine.contracts import ColumnInfo, Relationship, TableInfo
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
    from opspilot_ai_engine.schema_catalog import quote_ident

    assert quote_ident("bookings") == "bookings"
    assert quote_ident("Bookings") == '"Bookings"'
    assert quote_ident("UserId") == '"UserId"'
    assert quote_ident("user") == '"user"'
    assert quote_ident('we"ird') == '"we""ird"'
