Step by step guide to releasing a new labgrid version.
labgrid follows the `calver <https://calver.org>`_ versioning scheme
``YY.MINOR[.MICRO]``.
The ``MINOR`` number starts at 0.
The ``MICRO`` number for stable releases starts at 1.

1. Check for relevant PRs that need a merge
===========================================

- `Milestones <https://github.com/labgrid-project/labgrid/milestones>`_
- `Fixes <https://github.com/labgrid-project/labgrid/pulls?q=label%3Afix>`_
- `Fixes for stable <https://github.com/labgrid-project/labgrid/pulls?q=is%3Apr+label%3A%22pick+to+stable%22>`_

2. Create a tag
===============

Wait for the CI to succeed on the commit you are about to tag.

Now create a (signed) tag of the new release.
If it should be signed (``-s``), your PGP-key has to be available on the
computer.
The release tag should start with a lower case ``v``, e.g. ``v24.0`` or
``v24.0.1``.

.. code-block:: bash

    git tag -s $VERSION

If you're happy with it, push it:

.. code-block:: bash

    git push upstream $VERSION

The CI should take care of the rest.
Make sure it succeeds and the new release is available on PyPi.

3. Create new stable branch
===========================

If this is not a ``MICRO`` release, push a new stable branch
``stable-YY.MINOR`` based on the release tag, e.g. for ``v26.1``:

.. code-block:: bash

    git checkout -b stable-26.1 v26.1
    git push upstream stable-26.1

Then add the release notes of the new stable branch to ``doc/changes.rst`` on
master, directly below the first ``.. release-notes::`` directive:

.. code-block:: rst

    .. release-notes::
       :branch: stable-26.1

Keep the blocks of older stable branches, otherwise their release notes vanish
from the documentation.

4. Draft a release
==================

On GitHub, draft a new release, add the changes in Markdown format and create a
discussion for the release:
https://github.com/labgrid-project/labgrid/releases/new

The release notes of the release can be generated with reno and pandoc for
Markdown conversion, e.g. for ``v26.1``:

.. code-block:: bash

    reno -q report --version v26.1 --no-show-source | pandoc -f rst -t gfm-raw_html --wrap=none

Or ``v26.1.1``:

.. code-block:: bash

    reno -q report --branch stable-26.1 --version v26.1.1 --no-show-source | pandoc -f rst -t gfm-raw_html --wrap=none
