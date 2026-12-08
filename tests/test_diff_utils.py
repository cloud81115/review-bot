from reviewbot.diff_utils import annotate_diff, commentable, parse_diff

MODIFIED_TWO_HUNKS = """\
diff --git a/app/orders.py b/app/orders.py
index 1111111..2222222 100644
--- a/app/orders.py
+++ b/app/orders.py
@@ -1,4 +1,5 @@
 import os
+import sys

 def a():
     return 1
@@ -20,5 +21,4 @@ def b():
     x = 1
-    y = 2
-    z = 3
+    y = 3
     return x + y

"""


def test_modified_file_with_two_hunks() -> None:
    files = parse_diff(MODIFIED_TWO_HUNKS)

    f = files["app/orders.py"]
    assert f.status == "modified"
    assert f.added_lines == {2, 22}
    # hunk 1: new lines 1-5; hunk 2: new lines 21-24
    assert f.commentable_lines == {1, 2, 3, 4, 5, 21, 22, 23, 24}
    assert not commentable(files, "app/orders.py", 10)  # between hunks
    assert not commentable(files, "app/orders.py", 25)  # after last hunk


def test_new_file() -> None:
    diff = """\
diff --git a/app/new.py b/app/new.py
new file mode 100644
index 0000000..3333333
--- /dev/null
+++ b/app/new.py
@@ -0,0 +1,3 @@
+def hello():
+    return "hi"
+
"""
    files = parse_diff(diff)

    f = files["app/new.py"]
    assert f.status == "added"
    assert f.added_lines == f.commentable_lines == {1, 2, 3}


def test_deleted_file_has_no_commentable_lines() -> None:
    diff = """\
diff --git a/app/old.py b/app/old.py
deleted file mode 100644
index 4444444..0000000
--- a/app/old.py
+++ /dev/null
@@ -1,2 +0,0 @@
-def gone():
-    pass
"""
    files = parse_diff(diff)

    f = files["app/old.py"]
    assert f.status == "deleted"
    assert f.commentable_lines == set()
    assert not commentable(files, "app/old.py", 1)


def test_renamed_file_with_changes_uses_new_path() -> None:
    diff = """\
diff --git a/app/util.py b/app/helpers.py
similarity index 90%
rename from app/util.py
rename to app/helpers.py
index 5555555..6666666 100644
--- a/app/util.py
+++ b/app/helpers.py
@@ -1,3 +1,3 @@
 def f():
-    return 1
+    return 2

"""
    files = parse_diff(diff)

    assert list(files) == ["app/helpers.py"]
    f = files["app/helpers.py"]
    assert f.status == "renamed"
    assert f.old_path == "app/util.py"
    assert f.added_lines == {2}
    assert f.commentable_lines == {1, 2, 3}


def test_pure_rename_without_hunks() -> None:
    diff = """\
diff --git a/a.py b/b.py
similarity index 100%
rename from a.py
rename to b.py
"""
    files = parse_diff(diff)

    assert files["b.py"].status == "renamed"
    assert files["b.py"].commentable_lines == set()


def test_multiple_files_and_binary() -> None:
    diff = MODIFIED_TWO_HUNKS + """\
diff --git a/logo.png b/logo.png
index 7777777..8888888 100644
Binary files a/logo.png and b/logo.png differ
diff --git a/README.md b/README.md
index 9999999..aaaaaaa 100644
--- a/README.md
+++ b/README.md
@@ -3 +3 @@
-old
+new
"""
    files = parse_diff(diff)

    assert set(files) == {"app/orders.py", "logo.png", "README.md"}
    assert files["logo.png"].commentable_lines == set()
    assert files["README.md"].added_lines == {3}  # "@@ -3 +3 @@" means a count of 1


def test_content_lines_that_look_like_headers() -> None:
    # Removing "-- note" shows as "--- note"; adding "++ x" shows as "+++ x".
    diff = """\
diff --git a/schema.sql b/schema.sql
index 1..2 100644
--- a/schema.sql
+++ b/schema.sql
@@ -1,3 +1,3 @@
 SELECT 1;
--- note
+++ x
 SELECT 2;
"""
    files = parse_diff(diff)

    assert list(files) == ["schema.sql"]
    assert files["schema.sql"].added_lines == {2}
    assert files["schema.sql"].commentable_lines == {1, 2, 3}


def test_no_newline_marker_is_ignored() -> None:
    diff = """\
diff --git a/a.txt b/a.txt
index 1..2 100644
--- a/a.txt
+++ b/a.txt
@@ -1 +1 @@
-old
\\ No newline at end of file
+new
\\ No newline at end of file
"""
    files = parse_diff(diff)

    assert files["a.txt"].commentable_lines == {1}


def test_empty_diff() -> None:
    assert parse_diff("") == {}


def test_annotate_diff_numbers_new_file_lines() -> None:
    annotated = annotate_diff(MODIFIED_TWO_HUNKS).splitlines()

    assert annotated[:5] == [
        "diff --git a/app/orders.py b/app/orders.py",
        "index 1111111..2222222 100644",
        "--- a/app/orders.py",
        "+++ b/app/orders.py",
        "@@ -1,4 +1,5 @@",
    ]
    assert annotated[5:7] == ["    1  import os", "    2 +import sys"]
    # second hunk: removed lines have a blank prefix and do not advance the count
    assert annotated[10:15] == [
        "@@ -20,5 +21,4 @@ def b():",
        "   21      x = 1",
        "      -    y = 2",
        "      -    z = 3",
        "   22 +    y = 3",
    ]


def test_annotate_diff_matches_commentable_lines() -> None:
    files = parse_diff(MODIFIED_TWO_HUNKS)
    numbered = {
        int(line[:5])
        for line in annotate_diff(MODIFIED_TWO_HUNKS).splitlines()
        if line[:5].strip().isdigit()
    }

    assert numbered == files["app/orders.py"].commentable_lines
