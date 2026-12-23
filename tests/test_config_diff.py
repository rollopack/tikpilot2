"""Tests for comparing RouterOS configuration exports."""


def test_config_diff_ignores_the_export_header():
    """
    Шапка экспорта в сравнении не участвует.

    RouterOS пишет в первую строку дату и версию, поэтому две одинаковые
    конфигурации отличались бы всегда, и ответ «изменений нет» не наступал
    бы никогда. А нужен обычно именно он.
    """
    from app.configdiff import compare, is_volatile

    assert is_volatile("# aug/06/2026 08:44:00 by RouterOS 7.14.3")
    assert is_volatile("# 2026-08-06 08:44:00 by RouterOS 7.14.3")
    assert not is_volatile("/ip address")
    assert not is_volatile("# comment about the rule")

    old = [
        "# aug/05/2026 03:00:01 by RouterOS 7.14.3",
        "/ip address",
        "add address=10.0.0.1/24 interface=ether1",
        "/ip dns",
        "set servers=8.8.8.8",
    ]
    same = ["# aug/06/2026 03:00:02 by RouterOS 7.14.3"] + old[1:]

    result = compare(old, same)
    assert result["same"], result["rows"]
    assert result["added"] == 0 and result["removed"] == 0

    changed = list(same)
    changed[-1] = "set servers=1.1.1.1"
    result = compare(old, changed)
    assert not result["same"]
    assert result["added"] == 1 and result["removed"] == 1
    texts = {row["kind"]: row["text"] for row in result["rows"] if row["kind"] in ("add", "del")}
    assert texts["add"] == "set servers=1.1.1.1"
    assert texts["del"] == "set servers=8.8.8.8"


def test_diff_side_by_side_pairs_the_replaced_line():
    """
    Изменённая строка стоит напротив своей пары, а не съезжает вниз.

    В этом весь смысл двух колонок: замена видна как замена. В едином
    списке она выглядит как «минус здесь, плюс где-то ниже», и совпадают
    ли они между собой, приходится решать глазами.
    """
    from app.configdiff import compare_sides

    old = [
        "# aug/05/2026 03:00:01 by RouterOS 7.14.3",
        "/ip dns",
        "set servers=8.8.8.8",
    ]
    new = [
        "# aug/06/2026 03:00:02 by RouterOS 7.14.3",
        "/ip dns",
        "set servers=1.1.1.1",
    ]

    result = compare_sides(old, new)
    assert result["changes"] == 2
    changed = [row for row in result["rows"] if row["kind"] == "change"]
    assert len(changed) == 1
    assert changed[0]["left"] == "set servers=8.8.8.8"
    assert changed[0]["right"] == "set servers=1.1.1.1"
    # Номера настоящие, из файла: по ним человек находит место в скачанном .rsc
    assert changed[0]["left_no"] == 3 and changed[0]["right_no"] == 3


def test_diff_side_by_side_folds_untouched_parts():
    """
    Неизменные куски сворачиваются и подписаны словами.

    Раньше на их месте стояло `@@ -77,8 +77,7 @@`. Эти числа понятны тому,
    кто живёт в `git diff`, и не отвечают ни на один вопрос, который
    задают, глядя на конфиг.
    """
    from app.configdiff import compare_sides

    old = ["/ip dns"] + [f"add comment=строка-{n}" for n in range(40)]
    new = list(old)
    new[20] = "add comment=правка"

    result = compare_sides(old, new)
    skips = [row for row in result["rows"] if row["kind"] == "skip"]
    assert skips, "неизменные строки не свёрнуты"
    assert all(row["skipped"] > 0 for row in skips)
    assert not any(row.get("text", "").startswith("@@") for row in result["rows"])

    # Вокруг правки соседние строки остались: без них непонятно, где мы
    same = [row for row in result["rows"] if row["kind"] == "same"]
    assert len(same) >= 6
