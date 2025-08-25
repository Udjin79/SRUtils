from requests import Session, Response
from csv import DictWriter
from typing import Generator, Optional
from dataclasses import dataclass, field
from time import sleep
import sys
import json

# ====== CONFIG ======
username = "Admin_Username" # admin username
password = "12345678901234567890" # app password
workspace = "workspace" # value as seen in your URL bar when navigating to something like workspace permissions
api_url = "https://api.bitbucket.org"
# ====================

session = Session()
session.auth = (username, password)
session.headers.update({'Accept': 'application/json', 'Content-type': 'application/json'})

AUDIT_TXT = "audit_report.txt"
CSV_PATH = "audit.csv"
UNAVAILABLE_MSG = "Repository currently not available."

def log_line(line: str) -> None:
    print(line)
    with open(AUDIT_TXT, "+a", encoding="utf-8") as f:
        f.write(line + "\n")

@dataclass
class Group:
    name: str
    slug: str
    permission: str = field(default_factory=lambda: "")

    def __str__(self) -> str:
        return self.name

@dataclass
class User:
    display_name: str
    uuid: str
    permission: str

    def __str__(self):
        return self.display_name

class API:
    @staticmethod
    def get_api(endpoint: str, params: Optional[dict] = None, ctx: str = "") -> Response:
        while True:
            r = session.get(endpoint, params=params)
            if API.api_rate_limited(r.status_code):
                continue
            if r.status_code == 401:
                raise RuntimeError(f'401 Unauthorized @ {endpoint} ctx="{ctx}" params={params}')
            if r.status_code == 403:
                body = (r.text or "")[:500]
                raise RuntimeError(f'403 Forbidden @ {endpoint} ctx="{ctx}" params={params} body={body}')
            if r.status_code >= 400:
                body = (r.text or "")[:500]
                raise RuntimeError(f'{r.status_code} Error @ {endpoint} ctx="{ctx}" params={params} body={body}')
            return r

    @staticmethod
    def api_rate_limited(status_code: int) -> bool:
        if status_code == 429:
            log_line('WARN: Hit API rate limit, sleeping for 60s then retrying...')
            sleep(60)
            return True
        return False

    @staticmethod
    def paged(next_page: Optional[str], page: Optional[int]):
        if next_page is None:
            return None
        if page is None:
            page = 1
        return page + 1

@dataclass
class Repo:
    name: str
    slug: str
    users: list = field(default_factory=list)
    groups: list = field(default_factory=list)
    admin_users: list = field(default_factory=list)
    admin_groups: list = field(default_factory=list)
    write_users: list = field(default_factory=list)
    write_groups: list = field(default_factory=list)
    read_users: list = field(default_factory=list)
    read_groups: list = field(default_factory=list)
    status: str = "ok"  # ok | users-unavailable | groups-unavailable | partial | error

    def __post_init__(self):
        # Users (with retry/skip for transient unavailable)
        users_ok = True
        try:
            for user in safe_get_repo_user_permissions(self):
                self.users.append(user)
        except Exception as e:
            users_ok = False
            self.status = "error" if self.status == "ok" else self.status
            log_line(f'ERROR users repo="{self.slug}": {e}')

        # Groups (legacy v1.0 endpoint; may 403 even when users succeed)
        groups_ok = True
        try:
            for group in safe_get_repo_group_permissions(self):
                self.groups.append(group)
        except RuntimeError as e:
            msg = str(e)
            if UNAVAILABLE_MSG in msg:
                groups_ok = False
                self.status = "groups-unavailable" if self.status == "ok" else "partial"
                log_line(f'SKIP groups repo="{self.slug}": {UNAVAILABLE_MSG}')
            else:
                groups_ok = False
                self.status = "error" if self.status == "ok" else self.status
                log_line(f'ERROR groups repo="{self.slug}": {e}')
        except Exception as e:
            groups_ok = False
            self.status = "error" if self.status == "ok" else self.status
            log_line(f'ERROR groups repo="{self.slug}": {e}')

        if not users_ok and self.status == "ok":
            self.status = "users-unavailable"
        if users_ok and not groups_ok and self.status == "ok":
            self.status = "groups-unavailable"
        if users_ok and groups_ok and self.status == "ok":
            self.status = "ok"
        if (users_ok ^ groups_ok) and self.status == "ok":
            self.status = "partial"

        # Build role lists
        self.admin_users = [u.display_name for u in self.users if (u.permission or "").lower() == "admin"]
        self.admin_groups = [g.name for g in self.groups if (g.permission or "").lower() == "admin"]
        self.write_users = [u.display_name for u in self.users if (u.permission or "").lower() == "write"]
        self.write_groups = [g.name for g in self.groups if (g.permission or "").lower() == "write"]
        self.read_users = [u.display_name for u in self.users if (u.permission or "").lower() == "read"]
        self.read_groups = [g.name for g in self.groups if (g.permission or "").lower() == "read"]

    def print_permissions(self):
        self._output_line(f'-----Repo: "{self.name}" ({self.slug}) | status: {self.status} -----')
        self._output_line('  Admin Users:')
        self._output_line('    ' + ', '.join(self.admin_users) if self.admin_users else '    (none)')
        self._output_line('  Admin Groups:')
        self._output_line('    ' + ', '.join(self.admin_groups) if self.admin_groups else '    (none)')
        self._output_line('  Write Users:')
        self._output_line('    ' + ', '.join(self.write_users) if self.write_users else '    (none)')
        self._output_line('  Write Groups:')
        self._output_line('    ' + ', '.join(self.write_groups) if self.write_groups else '    (none)')
        self._output_line('  Read Users:')
        self._output_line('    ' + ', '.join(self.read_users) if self.read_users else '    (none)')
        self._output_line('  Read Groups:')
        self._output_line('    ' + ', '.join(self.read_groups) if self.read_groups else '    (none)')

    @staticmethod
    def _output_line(line):
        log_line(line)

def get_repos(page: int = None, limit: int = 1000) -> Generator[Repo, None, None]:
    endpoint = f'{api_url}/2.0/repositories/{workspace}'
    while True:
        params = {'page': page, 'limit': limit}
        r = API.get_api(endpoint, params, ctx="list_repos")
        r_json = r.json()
        for raw_repo in r_json.get('values', []):
            name = raw_repo.get('name') or raw_repo.get('slug') or 'unknown'
            slug = raw_repo.get('slug') or raw_repo.get('full_name', '').split('/')[-1]
            if not slug:
                log_line(f'WARN: Skipping repo with missing slug payload={json.dumps(raw_repo)[:200]}')
                continue
            yield Repo(name, slug)
        page = API.paged(r_json.get('next'), page)
        if page is None:
            return

def get_repo_user_permissions(repo: Repo, page: int = None, limit: int = 1000) -> Generator[User, None, None]:
    endpoint = f'{api_url}/2.0/workspaces/{workspace}/permissions/repositories/{repo.slug}'
    while True:
        params = {'page': page, 'limit': limit}
        r = API.get_api(endpoint, params, ctx=f'users repo={repo.slug}')
        r_json = r.json()
        for permission in r_json.get('values', []):
            user = permission.get('user') or {}
            yield User(
                user.get('display_name', '(unknown)'),
                user.get('uuid', ''),
                permission.get('permission', '')
            )
        page = API.paged(r_json.get('next'), page)
        if page is None:
            return

def get_repo_group_permissions(repo: Repo) -> Generator[Group, None, None]:
    # Legacy v1.0 endpoint
    endpoint = f'{api_url}/1.0/group-privileges/{workspace}/{repo.slug}'
    r = API.get_api(endpoint, ctx=f'groups repo={repo.slug}')
    r_json = r.json()
    for permission in r_json or []:
        group = (permission or {}).get('group') or {}
        yield Group(
            group.get('name', '(unknown)'),
            group.get('slug', ''),
            permission.get('privilege', '')
        )

def _retry_unavailable(generator_fn, desc: str, retries: int, delay_sec: int):
    tries = 0
    while True:
        try:
            yield from generator_fn()
            return
        except RuntimeError as e:
            msg = str(e)
            if UNAVAILABLE_MSG in msg and tries < retries:
                tries += 1
                log_line(f'WARN {desc}: unavailable, retrying in {delay_sec}s ({tries}/{retries})')
                sleep(delay_sec)
                continue
            raise

def safe_get_repo_user_permissions(repo: Repo, retries: int = 2, delay_sec: int = 5):
    gen = lambda: get_repo_user_permissions(repo)
    yield from _retry_unavailable(gen, f'users repo="{repo.slug}"', retries, delay_sec)

def safe_get_repo_group_permissions(repo: Repo, retries: int = 2, delay_sec: int = 5):
    gen = lambda: get_repo_group_permissions(repo)
    yield from _retry_unavailable(gen, f'groups repo="{repo.slug}"', retries, delay_sec)

def write_csv(repos: list[Repo]):
    with open(CSV_PATH, "+w", newline='', encoding="utf-8") as csvfile:
        fieldnames = [
            'Repository_Name', 'Repository_Slug', 'Status',
            'Admin_Users', 'Admin_Groups',
            'Write_Users', 'Write_Groups',
            'Read_Users', 'Read_Groups'
        ]
        writer = DictWriter(csvfile, fieldnames=fieldnames)
        writer.writeheader()
        for repo in repos:
            row = {
                'Repository_Name': repo.name,
                'Repository_Slug': repo.slug,
                'Status': repo.status,
                'Admin_Users': '; '.join(repo.admin_users),
                'Admin_Groups': '; '.join(repo.admin_groups),
                'Write_Users': '; '.join(repo.write_users),
                'Write_Groups': '; '.join(repo.write_groups),
                'Read_Users': '; '.join(repo.read_users),
                'Read_Groups': '; '.join(repo.read_groups),
            }
            writer.writerow(row)

def main() -> None:
    with open(AUDIT_TXT, "w", encoding="utf-8") as f:
        f.write("Bitbucket permissions audit\n")

    repos: list[Repo] = []
    for repo in get_repos():
        repo.print_permissions()
        repos.append(repo)

    write_csv(repos)
    log_line(f"CSV written to {CSV_PATH}")

if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        log_line("Interrupted by user.")
        sys.exit(130)
    except Exception as e:
        log_line(f"FATAL: {e}")
        sys.exit(1)
