"""Parameterized reads against one audience's security-barrier views only."""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Literal

import psycopg
from psycopg import sql

Audience = Literal["public", "family"]
Record = dict[str, Any]

PEOPLE_SCOPES = {
    "tree": ["tree"],
    "tree_possible": ["tree", "possible"],
    "possible": ["possible"],
    "other": ["other"],
    "all": [],
}


class Repository:
    def __init__(self, connection: Any, audience: Audience) -> None:
        self.connection = connection
        self.schema = sql.Identifier("site_" + audience)

    def rows(self, query: str, params: tuple[Any, ...] = ()) -> list[Record]:
        with self.connection.cursor() as cursor:
            cursor.execute(sql.SQL(query).format(ns=self.schema), params)
            return [dict(row[0]) for row in cursor.fetchall()]

    def get(self, record_id: str, categories: list[str]) -> Record | None:
        rows = self.rows(
            """SELECT CASE WHEN category IN ('assertions','alternatives','history')
            THEN document || jsonb_build_object('collection',category) ELSE document END
            FROM {ns}.entity WHERE id=%s AND category=ANY(%s)""",
            (record_id, categories),
        )
        return rows[0] if rows else None

    def claims(self, ids: list[str]) -> list[Record]:
        return self.rows(
            """SELECT DISTINCT e.document || jsonb_build_object('collection',e.category)
            FROM {ns}.entity e JOIN {ns}.assertion_subject s ON s.assertion_id=e.id
            WHERE s.ref_id=ANY(%s) ORDER BY 1""",
            (ids,),
        )

    def search(self, query: str, offset: int, scope: str = "all") -> list[Record]:
        # The owner picker still requests an unrestricted, name-ordered list.
        return self.people_page(query, offset, scope, "name_asc")[0]

    def people_page(
        self, query: str, offset: int, scope: str, sort: str
    ) -> tuple[list[Record], int]:
        rows, counts = self.people_with_counts(query, offset, scope, sort)
        return rows, counts[scope]

    def people_with_counts(
        self, query: str, offset: int, scope: str, sort: str
    ) -> tuple[list[Record], dict[str, int]]:
        # Every token must match authorized names/record names, dates or places.
        # No source prose, relationship text, private counts, or raw corpus query.
        field, _, direction = sort.partition("_")
        if field not in {"birth", "death", "name"} or direction not in {"asc", "desc"}:
            raise ValueError("Invalid people sort")
        order = "DESC" if direction == "desc" else "ASC"
        params: tuple[Any, ...] = (query.split(), scope, PEOPLE_SCOPES[scope])
        years = ""
        ordering = f"name {order}, id"
        if field != "name":
            # Only date sorts need an event scan, even on a generic plan.
            # Use the person's own accepted year, never a record alias or alternative.
            # Null out disputed years here: filtering groups with HAVING made
            # PostgreSQL estimate one row and repeatedly scan all years per match.
            years = """ LEFT JOIN (
              SELECT person_id,
                     CASE WHEN bool_and(category = 'assertions' AND d->>'normalized' IS NOT NULL
                            AND coalesce(d->>'calendar','gregorian') = 'gregorian'
                            AND coalesce(d->>'precision','exact') IN ('exact','about'))
                         AND count(DISTINCT (d->>'normalized', coalesce(d->>'precision','exact'))) = 1
                       THEN left(min(d->>'normalized'),4) END AS year,
                     min(coalesce(d->>'precision','exact')) = 'about' AS approximate
              FROM (
                SELECT document->>'subject_id' AS person_id, category,
                       document->'value'->'date' AS d
                FROM {ns}.entity
                WHERE category IN ('assertions','alternatives')
                  AND document->>'assertion_type' = %s
              ) events GROUP BY person_id
            ) years ON years.person_id=matches.id"""
            params += ("person." + field,)
            ordering = f"year {order} NULLS LAST, (year IS NOT NULL AND approximate), name, id"
        page = self.rows(
            """WITH people AS (SELECT id, document FROM {ns}.person), subjects AS (
              SELECT id AS person_id,id AS subject_id FROM people
              UNION
              SELECT p.id, CASE WHEN a.document->>'subject_id'=p.id
                THEN a.document->'value'->>'other_id' ELSE a.document->>'subject_id' END
              FROM people p JOIN {ns}.assertion_subject s ON s.ref_id=p.id
              JOIN {ns}.assertion a ON a.id=s.assertion_id
              WHERE a.document->>'assertion_type'='identity.same_person'
            ), searchable AS (
              SELECT s.person_id AS id, coalesce(string_agg(
                CASE WHEN e.document->>'assertion_type'='person.name'
                  THEN concat_ws(' ', e.document->'value'->>'raw',
                    e.document->'value'->>'normalized') ELSE concat_ws(' ',
                    e.document->'value'->'date'->>'raw',
                    e.document->'value'->'date'->>'normalized',
                    e.document->'value'->>'raw_place') END,' '),'') AS words
              FROM subjects s
              LEFT JOIN {ns}.entity e ON e.document->>'subject_id'=s.subject_id
                AND e.category IN ('assertions','alternatives')
              GROUP BY s.person_id
            ), searched AS (
              SELECT p.id, p.document,
                     lower(coalesce(display.document->'value'->>'raw','Name not yet established')) AS name
              FROM people p JOIN searchable s USING(id)
              LEFT JOIN {ns}.assertion display
                ON display.id=p.document->>'display_name_assertion_id'
              WHERE NOT EXISTS (SELECT 1 FROM unnest(%s::text[]) token
                                WHERE strpos(lower(s.words),lower(token))=0)
            ), matches AS (
              SELECT * FROM searched
              WHERE %s = 'all' OR document->>'family_scope' = ANY(%s::text[])
            ) SELECT jsonb_build_object(
              'groups', ARRAY(SELECT jsonb_build_array(document->>'family_scope', count(*))
                              FROM searched GROUP BY document->>'family_scope'),
              'people', ARRAY(SELECT document FROM matches"""
            + years
            + " ORDER BY "
            + ordering
            + " LIMIT 26 OFFSET %s))",
            (*params, offset),
        )[0]
        groups = dict(page["groups"])
        # Combined scopes overlap. Count each matching person once, even for
        # legacy projections where only All people includes unclassified rows.
        counts = {
            key: sum(groups.get(value, 0) for value in values)
            if key != "all"
            else sum(groups.values())
            for key, values in PEOPLE_SCOPES.items()
        }
        return page["people"], counts

    def sources(self, query: str, kind: str, offset: int, sort: str = "title_asc") -> list[Record]:
        if sort not in {"title_asc", "title_desc"}:
            raise ValueError("Invalid source sort")
        # Bind kind twice: an empty value selects all types; otherwise require equality.
        order = "DESC" if sort == "title_desc" else "ASC"
        return self.rows(
            """SELECT document FROM {ns}.source
            WHERE (%s = '' OR document->>'source_kind' = %s)
              AND NOT EXISTS (SELECT 1 FROM unnest(%s::text[]) token
                WHERE strpos(lower(document->>'title'),lower(token))=0)
            ORDER BY lower(document->>'title') """
            + order
            + ", id LIMIT 26 OFFSET %s",
            (kind, kind, query.split(), offset),
        )

    def source_kind_counts(self, query: str) -> list[Record]:
        # Deliberately omit the selected kind: options reflect title matches.
        return self.rows(
            """SELECT jsonb_build_object('value',document->>'source_kind','count',count(*))
            FROM {ns}.source
            WHERE NOT EXISTS (SELECT 1 FROM unnest(%s::text[]) token
                WHERE strpos(lower(document->>'title'),lower(token))=0)
            GROUP BY document->>'source_kind'""",
            (query.split(),),
        )

    def listing_token(self) -> str:
        with self.connection.cursor() as cursor:
            cursor.execute(sql.SQL("SELECT token FROM {ns}.listing_token").format(ns=self.schema))
            row = cursor.fetchone()
            if row is None:
                raise RuntimeError("Serving projection unavailable")
            return str(row[0])

    def source_items(self, source_id: str, category: str) -> list[Record]:
        return self.rows(
            "SELECT document FROM {ns}.entity WHERE category=%s AND document->>'source_id'=%s ORDER BY id",
            (category, source_id),
        )

    def has_stories(self) -> bool:
        with self.connection.cursor() as cursor:
            cursor.execute(
                sql.SQL("SELECT EXISTS (SELECT FROM {}.narrative WHERE document ? 'story')").format(
                    self.schema
                )
            )
            return bool(cursor.fetchone()[0])

    def stories(self, offset: int) -> list[Record]:
        return self.rows(
            """SELECT jsonb_build_object('id',id,'title',document->>'title')
            FROM {ns}.narrative WHERE document ? 'story'
            ORDER BY lower(document->>'title'),id LIMIT 26 OFFSET %s""",
            (offset,),
        )

    def narratives(self, person_id: str) -> list[Record]:
        return self.rows(
            "SELECT document FROM {ns}.narrative WHERE document->'subjects' ? %s ORDER BY id",
            (person_id,),
        )

    def source_claims(self, source_id: str) -> list[Record]:
        return self.rows(
            """SELECT DISTINCT a.document
            FROM {ns}.assertion a
            CROSS JOIN LATERAL jsonb_array_elements(
                coalesce(a.document->'evidence','[]'::jsonb)) e
            JOIN {ns}.citation c ON c.id=e->>'citation_id'
            WHERE c.document->>'source_id'=%s""",
            (source_id,),
        )


class PostgresStore:
    def __init__(
        self,
        public_dsn: str,
        family_dsn: str | None = None,
        *,
        public_token: str | None = None,
        family_token: str | None = None,
    ) -> None:
        self.tokens = {"public": public_token, "family": family_token}
        if any(t is not None for t in self.tokens.values()) and not all(
            isinstance(t, str) and re.fullmatch(a + ":[0-9a-f]{64}", t)
            for a, t in self.tokens.items()
        ):
            raise ValueError("both audience projection tokens are required")
        self.dsns = {"public": public_dsn, "family": family_dsn}

    @contextmanager
    def open(self, audience: Audience) -> Iterator[Repository]:
        dsn = self.dsns[audience]
        if not dsn:
            raise RuntimeError("Serving connection unavailable")
        with psycopg.connect(dsn, connect_timeout=5) as connection:
            # Reject privileged/misconfigured web credentials. A public connection
            # must not possess family grants, even before SET ROLE.
            row = connection.execute(
                """SELECT rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls,
                has_schema_privilege(session_user,'genealogy','USAGE'),
                has_schema_privilege(session_user,'site_family','USAGE')
                FROM pg_roles WHERE rolname=session_user"""
            ).fetchone()
            if row is None or row[0] or row[1] or (audience == "public" and row[2]):
                raise RuntimeError("Serving credentials must be least privilege")
            connection.commit()
            with connection.transaction():
                connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                connection.execute("SET LOCAL statement_timeout='5s'")
                connection.execute(
                    sql.SQL("SET LOCAL ROLE {}").format(
                        sql.Identifier("genealogy_" + audience + "_ro")
                    )
                )
                repository = Repository(connection, audience)
                # Startup measures entity rows and assertion links. This transaction
                # binds its document token across normal publication changes.
                token = self.tokens[audience]
                if token is not None and repository.listing_token() != token:
                    raise RuntimeError("Serving projection differs from installed release")
                yield repository
