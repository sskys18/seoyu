#!/usr/bin/env python3
"""Stage archived receipt evidence without authorizing any writer or ACK."""

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tarfile


PREFIX = PurePosixPath('.gjc/knowledge/receipts')
MAX_FILE = 8 * 1024 * 1024


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


def verify_commit(document, vault):
    if not isinstance(document, dict) or document.get('write_state') != 'applied':
        return False
    sync = document.get('sync')
    if not isinstance(sync, dict) or sync.get('state') != 'succeeded':
        return False
    commit = sync.get('reference')
    files = document.get('files')
    if not isinstance(commit, str) or not re.fullmatch(r'[0-9a-f]{40}', commit) or not isinstance(files, list) or not files:
        return False
    def git(*args):
        return subprocess.run(['git', '-C', str(vault), *args], capture_output=True, check=False)
    if git('merge-base', '--is-ancestor', commit, 'HEAD').returncode:
        return False
    for entry in files:
        if not isinstance(entry, dict):
            return False
        path, digest = entry.get('path'), entry.get('after_sha256')
        if (not isinstance(path, str) or path.startswith('/') or '..' in PurePosixPath(path).parts
                or not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)):
            return False
        blob = git('show', f'{commit}:{path}')
        if blob.returncode or hashlib.sha256(blob.stdout).hexdigest() != digest:
            return False
    return True


def stage(archive, destination, vault=None):
    destination = Path(destination)
    if destination.exists() or destination.is_symlink():
        raise ValueError('destination must not exist')
    records = {}
    with tarfile.open(archive, 'r:gz') as source:
        for member in source:
            name = PurePosixPath(member.name)
            if name == PREFIX or PREFIX not in name.parents or member.isdir():
                continue
            relative = name.relative_to(PREFIX)
            if len(relative.parts) not in (1, 2) or '..' in relative.parts:
                raise ValueError('unsafe receipt archive path')
            if not member.isfile() or member.size > MAX_FILE or str(relative) in records:
                raise ValueError('unsafe or duplicate receipt archive entry')
            if len(relative.parts) == 1 and relative.name != 'telegram-admissions.json':
                raise ValueError('unexpected receipt root entry')
            if len(relative.parts) == 2 and relative.parts[0] not in ('pending', 'synced', 'blocked'):
                raise ValueError('unexpected receipt directory')
            stream = source.extractfile(member)
            data = stream.read(MAX_FILE + 1)
            if len(data) != member.size:
                raise ValueError('incomplete receipt entry')
            records[str(relative)] = data
    admissions = records.get('telegram-admissions.json')
    if admissions is None:
        raise ValueError('missing admissions')
    admission_doc = json.loads(admissions, object_pairs_hook=unique_object)
    if (not isinstance(admission_doc, dict) or set(admission_doc) != {'schema', 'by_document_id'}
            or admission_doc['schema'] != 'knowledge/1' or not isinstance(admission_doc['by_document_id'], dict)):
        raise ValueError('invalid admissions document')
    for doc_id, topics in admission_doc['by_document_id'].items():
        if (not re.fullmatch(r'telegram/-?[0-9]+/[1-9][0-9]*', doc_id)
                or not isinstance(topics, list) or not topics
                or any(t not in ('crypto', 'ai', 'general') for t in topics)
                or topics != sorted(set(topics))):
            raise ValueError('invalid admission')
    manifest = {}
    for name, data in records.items():
        if name != 'telegram-admissions.json':
            try:
                document = json.loads(data, object_pairs_hook=unique_object)
                valid = isinstance(document, dict) and document.get('schema') == 'knowledge/1'
            except (ValueError, UnicodeError):
                valid = False
            verified = valid and vault is not None and verify_commit(document, vault)
            manifest[name] = {'sha256': hashlib.sha256(data).hexdigest(), 'schema_valid': valid,
                              'status': 'commit-and-files-verified' if verified else 'unverified',
                              'reason': 'requires_receipt_and_provenance_review' if verified else 'vault_and_commit_unverified'}
    destination.mkdir(mode=0o700, parents=False)
    for name, data in records.items():
        target = destination / ('admissions' if name == 'telegram-admissions.json' else 'quarantine') / name
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with target.open('xb') as stream:
            os.chmod(target, 0o600)
            stream.write(data)
    report = {'schema': 'knowledge-reconciliation/1', 'admissions_sha256': hashlib.sha256(admissions).hexdigest(),
              'receipts': manifest, 'activation_allowed': False}
    target = destination / 'manifest.json'
    with target.open('x', encoding='utf-8') as stream:
        os.chmod(target, 0o600)
        json.dump(report, stream, sort_keys=True)
        stream.write('\n')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive')
    parser.add_argument('destination')
    parser.add_argument('--vault', help='read-only local vault checkout used to verify commit and note hashes')
    args = parser.parse_args()
    result = stage(args.archive, args.destination, args.vault)
    print(f"Staged {len(result['receipts'])} receipts in quarantine; activation remains held.")


if __name__ == '__main__':
    main()
