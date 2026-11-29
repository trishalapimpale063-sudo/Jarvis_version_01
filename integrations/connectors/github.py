"""
integrations/connectors/github.py — GitHub through its REST API with a personal access token.

Use a fine-grained token (github.com → Settings → Developer settings → Personal access tokens → Fine-grained), limited to
the repositories you choose, with Issues: read/write and Metadata: read. Creating issues and comments publishes them, so
JARVIS asks you on screen first.
"""
from __future__ import annotations

import requests

from integrations.base_connector import BaseConnector, Field, ToolSpec, params

API = "https://api.github.com"


class GitHubConnector(BaseConnector):
    id = "github"
    name = "GitHub"
    category = "Developer Tools"
    icon = "🐙"
    description = "Your GitHub repositories and issues: list and read; creating issues or comments asks you first."
    auth_kind = "token"
    fields = [Field("token", "Personal access token (fine-grained)", secret=True)]
    docs = "github.com/settings/personal-access-tokens"

    def _req(self, method: str, path: str, **kw):
        h = {"Authorization": f"Bearer {self.secrets().get('token', '')}", "Accept": "application/vnd.github+json",
             "X-GitHub-Api-Version": "2022-11-28"}
        return requests.request(method, API + path, headers=h, timeout=(8, 25), **kw)

    def test_connection(self) -> tuple[bool, str]:
        try:
            r = self._req("GET", "/user")
        except requests.RequestException as e:
            return False, f"Could not reach GitHub ({type(e).__name__})."
        if r.status_code != 200:
            return False, self.http_error("GitHub", r)
        return True, f"Signed in to GitHub as {r.json().get('login', '?')}."

    @staticmethod
    def _repo(a: dict) -> str:
        repo = str(a.get("repo") or "").strip().strip("/")
        if repo.count("/") != 1:
            raise ValueError("give the repository as owner/name")
        return repo

    def repos(self, a: dict) -> str:
        r = self._req("GET", "/user/repos", params={"per_page": max(1, min(50, int(a.get("limit") or 15))), "sort": "updated"})
        if r.status_code != 200:
            return "Could not list repositories: " + self.http_error("GitHub", r)
        return "Repositories:\n" + "\n".join(f"- {x['full_name']}{' (private)' if x.get('private') else ''}" for x in r.json())

    def issues(self, a: dict) -> str:
        try:
            repo = self._repo(a)
        except ValueError as e:
            return f"Could not list issues: {e}."
        r = self._req("GET", f"/repos/{repo}/issues", params={"state": a.get("state") or "open", "per_page": 20})
        if r.status_code != 200:
            return "Could not list issues: " + self.http_error("GitHub", r)
        rows = [f"#{i['number']} {i['title'][:100]} ({i['state']})" for i in r.json() if "pull_request" not in i]
        return f"Issues in {repo}:\n" + ("\n".join(rows) if rows else "none")

    def create_issue(self, a: dict) -> str:
        try:
            repo = self._repo(a)
        except ValueError as e:
            return f"Not created: {e}."
        r = self._req("POST", f"/repos/{repo}/issues", json={"title": a["title"], "body": a.get("body", "")})
        if r.status_code != 201:
            return "Not created: " + self.http_error("GitHub", r)
        return f"Created issue #{r.json().get('number')} in {repo}: {r.json().get('html_url', '')}"

    def comment(self, a: dict) -> str:
        try:
            repo = self._repo(a)
        except ValueError as e:
            return f"Not posted: {e}."
        r = self._req("POST", f"/repos/{repo}/issues/{int(a['number'])}/comments", json={"body": a["body"]})
        if r.status_code != 201:
            return "Not posted: " + self.http_error("GitHub", r)
        return f"Comment posted on {repo}#{a['number']}."

    def _tools(self) -> list[ToolSpec]:
        repo = ("STRING", "Repository as owner/name")
        return [
            ToolSpec("github_list_repos", "List the user's GitHub repositories (most recently updated first).",
                     params({"limit": ("INTEGER", "How many, default 15")}), self.repos, 1),
            ToolSpec("github_list_issues", "List issues of a GitHub repository.",
                     params({"repo": repo, "state": ("STRING", "open | closed | all")}, ["repo"]), self.issues, 1),
            ToolSpec("github_create_issue", "Create (publish) a GitHub issue. Asks first.",
                     params({"repo": repo, "title": ("STRING", "Issue title"), "body": ("STRING", "Issue text")}, ["repo", "title"]),
                     self.create_issue, 3, confirm=True),
            ToolSpec("github_comment_issue", "Post a comment on a GitHub issue or pull request. Asks first.",
                     params({"repo": repo, "number": ("INTEGER", "Issue number"), "body": ("STRING", "Comment")}, ["repo", "number", "body"]),
                     self.comment, 3, confirm=True),
        ]


CONNECTORS = [GitHubConnector]
