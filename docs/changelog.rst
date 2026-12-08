=========
Changelog
=========

1.5.0 (2026-12-08)
------------------

* Support Python 3.15.

  `PR #70 <https://github.com/adamchainz/inline-snapshot-django/pull/70>`__.

* Drop Python 3.10 support.

  `PR #75 <https://github.com/adamchainz/inline-snapshot-django/pull/75>`__.

* Add Django 6.1 support.

  `PR #63 <https://github.com/adamchainz/inline-snapshot-django/pull/63>`__.

* Drop Django 4.2 to 5.1 support.

  `PR #62 <https://github.com/adamchainz/inline-snapshot-django/pull/62>`__.

* Add :func:`.snapshot_cache_ops` to capture cache operations.

  `PR #80 <https://github.com/adamchainz/inline-snapshot-django/pull/80>`__.

* Add support for turning off fingerprinting.

  Thanks to penenkel in `PR #46 <https://github.com/adamchainz/inline-snapshot-django/pull/46>`__.

* Fix ``snapshot_queries()`` leaving debug cursor on when called with duplicate aliases.

  `PR #82 <https://github.com/adamchainz/inline-snapshot-django/pull/82>`__.

* Fix ``snapshot_queries()`` not restoring state when setup fails.

  `PR #83 <https://github.com/adamchainz/inline-snapshot-django/pull/83>`__.

* Fix ``snapshot_queries()`` failing for databases a test cannot use.

  `PR #84 <https://github.com/adamchainz/inline-snapshot-django/pull/84>`__.

* Switch package build backend from setuptools to `uv_build <https://docs.astral.sh/uv/concepts/build-backend/>`__.
  This makes builds with uv about nine times faster, since uv runs the backend natively, without creating a build environment or spawning a Python process.
  Additionally, source distributions no longer include test files, which setuptools previously included incompletely, missing the files needed to actually run them.

  `PR #69 <https://github.com/adamchainz/inline-snapshot-django/pull/69>`__.

1.4.0 (2026-02-12)
------------------

* Support dialect-specific SQL by passing ``dialect`` to sql-impressao.
  This fixes fingerprinting for some queries using dialect-specific SQL.

  `PR #42 <https://github.com/adamchainz/inline-snapshot-django/pull/42>`__.

* Drop Python 3.9 support.

1.3.0 (2025-09-18)
------------------

* Support Django 6.0.

1.2.0 (2025-09-09)
------------------

* Support Python 3.14.

1.1.0 (2025-06-04)
------------------

* Support capturing queries from multiple named database connections.

* Capture queries from all database connections by default.

1.0.0 (2025-06-03)
------------------

* Initial release.
