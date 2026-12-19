"""pytest harness for the vendored pin — not part of the upstream tree.

The repo's conftest.py sandboxes HERMES_HOME per test and creates ``<tmp>/hermes_test``; the
plugin's own ``test_screenshot_name_cannot_leave_the_folder`` asserts its ``tmp_path`` holds only
``shots``, which fails under that sandbox. The suite is run in isolation by
``test_vendored_upstream_suite_passes`` (which deletes this file), so ignore it here.
"""

collect_ignore_glob = ["tests/test_plugin.py"]
