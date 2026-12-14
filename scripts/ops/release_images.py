"""Bind three GHCR packages to one tested revision. No credentials in diagnostics."""
import hashlib
import json
import os
import re
import subprocess
import sys

ROLES = ('runtime', 'gpu', 'telemost')
SERVICES = {
    'init': 'runtime', 'api': 'runtime', 'analysis-worker': 'runtime',
    'calendar-scheduler': 'runtime', 'telegram': 'runtime', 'ollama-check': 'runtime',
    'worker': 'gpu', 'telemost-agent': 'telemost',
}
DIGEST = r'sha256:[0-9a-f]{64}'
FORMAT = '{"id":{{json .Id}},"os":{{json .Os}},"arch":{{json .Architecture}},"refs":{{json .RepoDigests}},"revision":{{with .Config.Labels}}{{json (index . "org.opencontainers.image.revision")}}{{else}}null{{end}}}'


class Refused(Exception):
    pass


def inspect_image(ref):
    result = subprocess.run(
        ['docker', 'image', 'inspect', '--format', FORMAT, ref],
        capture_output=True, timeout=30, check=True,
    )
    return json.loads(result.stdout)


def packages(repository, revision):
    if not re.fullmatch(r'[0-9a-f]{40}', revision):
        raise Refused('release_revision_invalid')
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9_.-]*', repository):
        raise Refused('release_repository_invalid')
    return {role: f'ghcr.io/{repository}-rc-{role}' for role in ROLES}


def checked_image(ref, revision):
    image = inspect_image(ref)
    if (image.get('revision') != revision or image.get('os') != 'linux'
            or image.get('arch') != 'amd64' or not re.fullmatch(DIGEST, image.get('id', ''))):
        raise Refused('release_image_identity_mismatch')
    if not isinstance(image.get('refs'), list) or not all(isinstance(s, str) for s in image['refs']):
        raise Refused('release_digests_invalid')
    return image


def verify_pulled(refs, revision, built=None):
    ids = set()
    for role, ref in refs.items():
        image = checked_image(ref, revision)
        if ref not in image['refs'] or (built is not None and image['id'] != built[role]):
            raise Refused('release_digest_mismatch')
        ids.add(image['id'])
    if len(ids) != len(ROLES):
        raise Refused('release_image_alias')


def published_refs(names, revision, built):
    refs = {}
    for role, name in names.items():
        image = checked_image(f'{name}:{revision}', revision)
        matches = {ref for ref in image['refs'] if ref.startswith(name + '@')}
        if len(matches) != 1:
            raise Refused('release_digest_ambiguous')
        refs[role] = matches.pop()
        if image['id'] != built[role]:
            raise Refused('release_tag_changed')
    manifest(names, revision, refs)
    verify_pulled(refs, revision, built)
    return refs


def manifest(names, revision, refs):
    digests = set()
    if set(refs) != set(ROLES):
        raise Refused('release_roles_invalid')
    for role, name in names.items():
        package, _, digest = refs[role].partition('@')
        if package != name or not re.fullmatch(DIGEST, digest):
            raise Refused('release_reference_invalid')
        digests.add(digest)
    if len(digests) != len(ROLES):
        raise Refused('release_digest_alias')
    data = {'revision': revision, 'platform': 'linux/amd64', 'images': refs}
    return json.dumps(data, sort_keys=True, separators=(',', ':')) + '\n'


def checksum(body):
    return hashlib.sha256(body.encode('ascii')).hexdigest()


def verify_compose(config, refs):
    services = config['services']
    if set(services) != set(SERVICES) | {'db'}:
        raise Refused('release_services_mismatch')
    for service, role in SERVICES.items():
        if services[service].get('image') != refs[role]:
            raise Refused('release_compose_mismatch')


def verify_four(config, refs):
    # The single-recorder deployment path must still reject this topology.
    services = config['services']
    slots = ['telemost-agent'] + [f'telemost-agent-{i}' for i in range(2, 5)]
    roles = {**SERVICES, 'recap-ingress': 'runtime', 'recap-gateway': 'runtime',
             **dict.fromkeys(slots, 'telemost')}
    if set(services) != set(roles) | {'db'}:
        raise Refused('release_services_mismatch')
    for name, role in roles.items():
        service = services[name]
        if (service.get('image') != refs[role] or service.get('build') is not None
                or service.get('pull_policy') != 'never'
                or service.get('scale', 1) != 1
                or service.get('deploy', {}).get('replicas', 1) != 1):
            raise Refused('release_compose_mismatch')
    for name in ['api', 'telegram', 'calendar-scheduler', *slots]:
        if services[name].get('labels', {}).get('org.psptm.recorders') != '4':
            raise Refused('release_pool_label')
        if name not in slots and services[name]['environment'].get('MINUTES_RECORDERS') != '4':
            raise Refused('release_pool_size')
    volumes = set()
    modes = set()
    for i, name in enumerate(slots, start=1):
        service = services[name]
        env = service['environment']
        modes.add(env.get('MINUTES_KNOWN_EMPTY_ENABLED'))
        if (env.get('MINUTES_SLOT') != str(i) or env.get('MINUTES_OCCUPANCY_OBSERVE') != '1'
                or env.get('AGENT_DATA_DIR') != '/data/telemost'
                or env.get('MINUTES_API_URL') != 'http://api:8080' or service.get('ports')):
            raise Refused('release_recorder_config')
        mounts = [v for v in service['volumes'] if v['target'] == '/data']
        if (len(mounts) != 1 or mounts[0]['type'] != 'volume' or mounts[0].get('read_only')
                or mounts[0]['source'] != ('recordings' if i == 1 else f'recorder{i}')):
            raise Refused('release_recorder_mount')
        volumes.add(config['volumes'][mounts[0]['source']]['name'])
    if len(volumes) != 4 or modes not in ({'0'}, {'1'}):
        raise Refused('release_recorder_isolation')


def main(mode):
    revision = os.environ['GITHUB_SHA']
    names = packages(os.environ['GITHUB_REPOSITORY'].lower(), revision)
    if mode == 'outputs':
        built = {role: os.environ['BUILT_' + role.upper() + '_ID'] for role in ROLES}
        refs = published_refs(names, revision, built)
        digest = checksum(manifest(names, revision, refs))
        for role in ROLES:
            print(f'{role}={refs[role]}')
        print(f'manifest_sha256={digest}')
        return
    if os.environ['RELEASE_SHA'] != revision:
        raise Refused('release_revision_mismatch')
    refs = {role: os.environ['RELEASE_' + role.upper()] for role in ROLES}
    body = manifest(names, revision, refs)
    if checksum(body) != os.environ['RELEASE_MANIFEST_SHA256']:
        raise Refused('release_manifest_mismatch')
    if mode == 'manifest':
        sys.stdout.write(body)
    elif mode == 'compose':
        verify_compose(json.load(sys.stdin), refs)
    elif mode == 'four-compose':
        verify_four(json.load(sys.stdin), refs)
    elif mode == 'pulled':
        verify_pulled(refs, revision)
    else:
        raise Refused('release_check_invalid')


if __name__ == '__main__':
    try:
        main(sys.argv[1])
    except Refused as exc:
        sys.exit(str(exc))
    except Exception:
        sys.exit('release_inspection_unavailable')
