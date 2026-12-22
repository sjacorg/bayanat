# -*- coding: utf-8 -*-
"""Run background work that ends up in front of a user as that user."""

from contextlib import contextmanager

from flask import current_app, g


@contextmanager
def acting_as(user):
    """Make `user` the current_user, so records mask what they cannot open.

    Without it a worker has no current_user and records serialize in full, which is right
    for history snapshots and wrong for anything handed to a user. Put all the database
    work inside: the app closes the session together with the context.
    """
    if user is None:
        raise ValueError("No user to act as")
    with current_app.test_request_context():
        g._login_user = user
        try:
            yield
        finally:
            g.pop("_login_user", None)
