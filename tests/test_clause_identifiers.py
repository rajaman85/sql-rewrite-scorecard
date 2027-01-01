# Copyright 2026 Zuhal Karadavut
# SPDX-License-Identifier: Apache-2.0

"""SQLite identifiers must not change the scope of a non-null guard."""

import unittest

from schema_gate import scan_sql_text

from sql_rewrite_scorecard.tokens import extract_clause_slices, is_case_end, parse_simple_comparison, tokenize_sql
from tests._helpers import fetch_rows, load_db


class TestClauseIdentifiers(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = load_db([
            'CREATE TABLE t (x INT, y INT NOT NULL, "window" INT, "offset" INT, "fetch" INT, "for" INT)',
            "INSERT INTO t VALUES (NULL, 11, 1, 1, 1, 1), (3, 2, 1, 1, 1, 1)",
            "CREATE TABLE s (z INT NOT NULL)",
            "INSERT INTO s VALUES (4)",
            'CREATE TABLE "window" (value INT)',
            'INSERT INTO "window" VALUES (2)',
        ])
        self.addCleanup(self.conn.close)

    def test_where_does_not_end_at_a_column_name(self) -> None:
        for name in ("window", "t.window", "offset", "fetch", "for", '"window"'):
            for pred in (f"{name} = 1", f"1 = {name}", f"1 + {name} = 2"):
                with self.subTest(pred=pred):
                    tail = f" FROM t WHERE x IS NOT NULL AND {pred} OR y = 11"
                    sql = "SELECT COUNT(x)" + tail
                    self.assertEqual(fetch_rows(self.conn, sql), [(1,)])
                    self.assertEqual(fetch_rows(self.conn, "SELECT COUNT(*)" + tail), [(2,)])
                    self.assertEqual([f.allowed for f in scan_sql_text(self.conn, sql, rules="rule02")], [False])

    def test_parameter_names_do_not_truncate_where(self) -> None:
        names = "where group having window order limit union intersect except fetch offset for and or case end between"
        for prefix in (":", "@", "$", "$ns::", ":1", "@2", "$3", "$ns::4"):
            for name in names.split():
                param = prefix + name
                for guard in ("1", ":case"):
                    for suffix in ("", " OR y = 11"):
                        with self.subTest(param=param, guard=guard, suffix=suffix):
                            tail = f" FROM t WHERE {guard} AND x IS NOT NULL AND y = {param}{suffix}"
                            self.check_count(tail, {"case": 1, param[1:]: 2}, safe=not suffix)

    def test_sqlite_parameter_names_stay_intact(self) -> None:
        params = (
            ":€order", "@x€limit", "#order", "$ns::€group",
            "$tag(;)", "$tag(--)", "$tag(a(order)", "$tag(a\u00a0;)",
        )
        for param in params:
            for suffix in ("", " OR y = 11"):
                with self.subTest(param=param, suffix=suffix):
                    tail = f" FROM t WHERE x IS NOT NULL AND y = {param}{suffix}"
                    self.check_count(tail, {param[1:]: 2}, safe=not suffix)

    def test_operator_after_completed_parameter(self) -> None:
        for param in ("$$", ":$", "@$", "#$", "$ns::", ":a::::", "$ns::$", ":or", ":case"):
            for gap in (" ", "/**/"):
                for op in ("OR", "AND"):
                    with self.subTest(param=param, gap=gap, op=op):
                        predicate = "y = 11" if op == "OR" else "y = 2"
                        tail = f" FROM t WHERE x IS NOT NULL AND {param}{gap}{op} {predicate}"
                        self.check_count(tail, {param[1:]: 1}, safe=op == "AND")

    def test_long_dollar_name_is_a_single_parameter(self) -> None:
        name = "$" * 1000
        self.assertEqual(self.conn.execute("SELECT " + name, {name[1:]: 7}).fetchone(), (7,))
        self.assertEqual(tokenize_sql(name + " OR"), [("BIND_NAME", name), ("WORD", "OR")])

    def test_non_ascii_column_name_does_not_end_where(self) -> None:
        for name in ("price€order", "lımıt", "unıon", "ıntersect"):
            self.conn.execute(f'ALTER TABLE t ADD COLUMN "{name}" INT DEFAULT 2')
            for suffix in ("", " OR y = 11"):
                with self.subTest(name=name, suffix=suffix):
                    self.check_count(f" FROM t WHERE x IS NOT NULL AND {name} = 2{suffix}", {}, safe=not suffix)

    def test_numeric_literals_and_numbered_parameters_before_or(self) -> None:
        for value in ("2.", "2. /* decimal */", "2.0", "2.e0", ":1", "@2", "$3"):
            with self.subTest(value=value):
                tail = f" FROM t WHERE x IS NOT NULL AND y = {value} OR y = 11"
                self.check_count(tail, {"1": 2, "2": 2, "3": 2}, safe=False)

    def check_count(self, tail: str, params: dict[str, int], *, safe: bool) -> None:
        counts = self.conn.execute("SELECT COUNT(x), COUNT(*)" + tail, params).fetchone()
        self.assertEqual(counts, (1, 1 if safe else 2))
        findings = scan_sql_text(self.conn, "SELECT COUNT(x)" + tail, rules="rule02")
        self.assertEqual([f.allowed for f in findings], [safe])

    def test_parameter_in_select_is_not_a_where_clause(self) -> None:
        sql = "SELECT COUNT(x), :where AND x IS NOT NULL AND y > 0 FROM t"
        self.assertEqual(self.conn.execute(sql, {"where": 1}).fetchone()[0], 1)
        self.assertEqual(extract_clause_slices(tokenize_sql(sql), frozenset({"WHERE"})), [])
        self.assertEqual([f.allowed for f in scan_sql_text(self.conn, sql, rules="rule02")], [False])

    def test_in_can_take_an_unquoted_table_name(self) -> None:
        tail = " FROM t WHERE x IS NOT NULL AND y IN window OR y = 11"
        sql = "SELECT COUNT(x)" + tail
        self.assertEqual(fetch_rows(self.conn, sql), [(1,)])
        self.assertEqual(fetch_rows(self.conn, "SELECT COUNT(*)" + tail), [(2,)])
        self.assertEqual([f.allowed for f in scan_sql_text(self.conn, sql, rules="rule02")], [False])

    def test_end_column_does_not_expose_a_case_condition(self) -> None:
        self.conn.execute('ALTER TABLE t ADD COLUMN "end" INT DEFAULT 1')
        for condition in ("end = 1", "t.end = 1", "1 = end", "1 + end = 2", '"end" = 1', "end BETWEEN 0 AND 2"):
            with self.subTest(condition=condition):
                tail = f" FROM t WHERE CASE WHEN {condition} AND x IS NOT NULL AND y > 0 THEN 1 ELSE 1 END"
                sql = "SELECT COUNT(x)" + tail
                self.assertEqual(fetch_rows(self.conn, sql), [(1,)])
                self.assertEqual(fetch_rows(self.conn, "SELECT COUNT(*)" + tail), [(2,)])
                self.assertEqual([f.allowed for f in scan_sql_text(self.conn, sql, rules="rule02")], [False])

    def test_real_case_end_restores_the_outer_boolean_scope(self) -> None:
        self.conn.execute('ALTER TABLE t ADD COLUMN "end" INT DEFAULT 1')
        for expr in ("CASE WHEN end = 1 THEN end ELSE 0 END", "CASE t.end WHEN 1 THEN CASE WHEN y > 0 THEN 1 END END"):
            for op, allowed in (("AND", True), ("OR", False)):
                with self.subTest(expr=expr, op=op):
                    tail = f" FROM t WHERE {expr} {op} x IS NOT NULL"
                    sql = "SELECT COUNT(x)" + tail
                    self.assertEqual(fetch_rows(self.conn, "SELECT COUNT(*)" + tail), [(1 if allowed else 2,)])
                    self.assertEqual([f.allowed for f in scan_sql_text(self.conn, sql, rules="rule02")], [allowed])

    def test_case_parameter_preserves_the_preceding_comparison(self) -> None:
        for param in (":case", "@case", "$case"):
            with self.subTest(param=param):
                sql = f"SELECT y FROM t WHERE y = NULL AND x = {param}"
                self.assertEqual(self.conn.execute(sql, {"case": 3}).fetchall(), [])
                findings = scan_sql_text(self.conn, sql, rules="rule16")
                self.assertEqual([(f.outer_column, f.allowed) for f in findings], [("y", False)])

    def test_keyword_shaped_operands_before_case_end(self) -> None:
        self.conn.execute('ALTER TABLE t ADD COLUMN "match" INT DEFAULT 1')
        for operand in (":and", "@and", "$and", "t.match", "match", "t.window"):
            for op, allowed in (("AND", True), ("OR", False)):
                with self.subTest(operand=operand, op=op):
                    where = f"WHERE CASE WHEN y > 0 THEN 1 ELSE {operand} END {op} x IS NOT NULL"
                    sql = f"SELECT COUNT(x) FROM t {where}"
                    counts = f"SELECT COUNT(x), COUNT(*) FROM t {where}"
                    self.assertEqual(self.conn.execute(counts, {"and": 1}).fetchone(), (1, 1 if allowed else 2))
                    self.assertEqual([f.allowed for f in scan_sql_text(self.conn, sql, rules="rule02")], [allowed])

    def test_end_as_operand_and_comparisons_inside_case(self) -> None:
        self.assertFalse(is_case_end(tokenize_sql("end = 1"), 0))
        expr = "CASE WHEN end = 1 AND x = 2 THEN 1 ELSE 0 END"
        comparison = parse_simple_comparison(tokenize_sql(expr + " = 1"))
        self.assertEqual(comparison, (tokenize_sql(expr), "=", [("NUM", "1")]))
        self.assertIsNone(parse_simple_comparison(tokenize_sql(expr + " = y = 1")))

    def test_pattern_operators_do_not_end_the_filter(self) -> None:
        for value, params in (("?", (1,)), (":and", {"and": 1}), ("@case", {"case": 1}), ("1", ())):
            for op in ("LIKE", "NOT LIKE", "GLOB"):
                with self.subTest(value=value, op=op):
                    tail = f" FROM t WHERE x IS NOT NULL AND {value} {op} window OR y = 11"
                    counts = self.conn.execute("SELECT COUNT(x), COUNT(*)" + tail, params).fetchone()
                    self.assertNotEqual(*counts)
                    findings = scan_sql_text(self.conn, "SELECT COUNT(x)" + tail, rules="rule02")
                    self.assertEqual([f.allowed for f in findings], [False])

    def test_disjunction_also_blocks_not_in_and_min(self) -> None:
        where = "x IS NOT NULL AND window = 1 OR y = 11"
        for rule, query, rewrite in [
            ("rule01", f"SELECT z FROM s WHERE z NOT IN (SELECT x FROM t WHERE {where})",
             f"SELECT z FROM s WHERE NOT EXISTS (SELECT 1 FROM t WHERE ({where}) AND t.x = s.z)"),
            ("rule13", f"SELECT x FROM t WHERE {where} ORDER BY x ASC LIMIT 1", f"SELECT MIN(x) FROM t WHERE {where}"),
        ]:
            with self.subTest(rule=rule):
                self.assertNotEqual(fetch_rows(self.conn, query), fetch_rows(self.conn, rewrite))
                self.assertEqual([f.allowed for f in scan_sql_text(self.conn, query, rules=rule)], [False])

    def test_real_clauses_still_end_the_filter(self) -> None:
        for suffix in ("WINDOW w AS (ORDER BY y)", "FETCH FIRST 1 ROW ONLY", "OFFSET 1 ROW", "FOR UPDATE"):
            with self.subTest(suffix=suffix):
                sql = f"SELECT COUNT(x) FROM t WHERE x IS NOT NULL {suffix}"
                where = extract_clause_slices(tokenize_sql(sql), frozenset({"WHERE"}))
                self.assertEqual(where, [tokenize_sql("x IS NOT NULL")])
                self.assertEqual([f.allowed for f in scan_sql_text(self.conn, sql, rules="rule02")], [True])
                bound = tokenize_sql(f"SELECT COUNT(x) FROM t WHERE y = ? {suffix}")
                self.assertEqual(extract_clause_slices(bound, frozenset({"WHERE"})), [tokenize_sql("y = ?")])
