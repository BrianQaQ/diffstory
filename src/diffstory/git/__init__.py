"""Git diff acquisition, unified diff parsing, and noise detection."""

from diffstory.git.noise import classify_file_noise, detect_language, is_test_file
from diffstory.git.parser import parse_unified_diff
from diffstory.git.runner import GitError, GitRunner

__all__ = [
    "GitError",
    "GitRunner",
    "classify_file_noise",
    "detect_language",
    "is_test_file",
    "parse_unified_diff",
]
