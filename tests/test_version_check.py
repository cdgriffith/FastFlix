# -*- coding: utf-8 -*-
import os
import re
from packaging import version

import requests


def test_version():
    with open("fastflix/version.py") as version_file:
        code_version = version.parse(re.search(r"__version__ *= *['\"](.+)['\"]", version_file.read()).group(1))

    url = "https://api.github.com/repos/cdgriffith/FastFlix/releases/latest"
    token = os.environ.get("GITHUB_TOKEN")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    data = requests.get(url, headers=headers, timeout=30).json()
    assert "tag_name" in data, f"GitHub API gave no release: {data.get('message')}"
    assert version.parse(data["tag_name"]) < code_version, (
        f"Last Release Version {version.parse(data['tag_name'])} vs Code Version {code_version}"
    )
