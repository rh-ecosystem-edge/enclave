"""Enclave versioning and installation history.

This package answers two questions about an Enclave installation:

* Which code is running? The *release line* is the major.minor of the
  management cluster OpenShift version the code ships as default (see
  :mod:`enclave.version.line`). The *identity* names the exact code: the
  bundle's ``.version`` file, or the git ``HEAD`` commit in a checkout (see
  :mod:`enclave.version.identity`).
* What has been done to this installation? Every completed Enclave
  modification operation appends an entry to the installation history file
  under the working directory (see :mod:`enclave.version.history`).

The ``enclave version`` and ``enclave history`` commands in
:mod:`enclave.version.cli` expose both to scripts and playbooks.
"""
