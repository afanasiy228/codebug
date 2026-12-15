"""Paths for CodeBug task repositories, including legacy flat checkouts."""
import os


def debug_root(repo):
    nested = os.path.join(repo, "debug")
    return nested if os.path.isdir(nested) else repo
