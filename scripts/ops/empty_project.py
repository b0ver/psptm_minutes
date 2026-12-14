"""Refuse initial staging or synthetic drills unless Docker proves isolation."""
import re
import subprocess
import sys


def require_empty(project):
    if not re.fullmatch(r'psptm-minutes-(?:staging(?:-smoke)?|restore-drill-[0-9]+)', project):
        raise SystemExit('project_name_refused')
    label = 'label=com.docker.compose.project=' + project
    # Compose can reuse a pre-existing, unlabelled volume with the default name.
    prefix = 'name=' + project + '_'
    for command in (
        ['ps', '-aq', '--filter', label],
        ['volume', 'ls', '-q', '--filter', label],
        ['network', 'ls', '-q', '--filter', label],
        ['volume', 'ls', '-q', '--filter', prefix],
        ['network', 'ls', '-q', '--filter', prefix],
    ):
        try:
            result = subprocess.run(['docker', *command], capture_output=True, timeout=15, check=True)
        except (OSError, subprocess.SubprocessError):
            raise SystemExit('project_inventory_unavailable') from None
        if result.stderr:
            raise SystemExit('project_inventory_unavailable')
        if result.stdout:
            raise SystemExit('project_not_empty')


if __name__ == '__main__':
    require_empty(sys.argv[1])
