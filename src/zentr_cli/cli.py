"""Command-line entry point."""
import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import webbrowser

import httpx

from . import __version__, auth
from .client import Client, ZentrError


def clean(value):
    return ''.join(c if c.isprintable() else '?' for c in str(value))


def emit(value, as_json=False):
    if as_json or isinstance(value, (dict, list)):
        print(json.dumps(value, ensure_ascii=True, indent=2))
    else:
        print(clean(value))


def size_label(value):
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return '?'
    for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB'):
        if amount < 1024 or unit == 'TiB':
            return f'{amount:.0f} {unit}' if unit == 'B' else f'{amount:.1f} {unit}'
        amount /= 1024


def when(value):
    try:
        return datetime.fromtimestamp(float(value), timezone.utc).strftime('%Y-%m-%d %H:%M')
    except (TypeError, ValueError, OSError, OverflowError):
        return '?'


def slugify(value):
    cleaned = '-'.join(part for part in
                       ''.join(c.lower() if c.isalnum() else '-' for c in str(value)).split('-')
                       if part)
    return cleaned[:63].strip('-') or 'site'


def hosting_state(project):
    if project.get('status') == 'suspended':
        return 'paused'
    if project.get('publicUrl'):
        return 'live'
    if project.get('activeDeploymentId'):
        return 'HTTPS pending'
    return 'draft'


def table(rows):
    rows = [[clean(v) for v in row] for row in rows]
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    for row in rows:
        print('  '.join(v.ljust(w) for v, w in zip(row, widths)).rstrip())


def run_drop(args):
    node = shutil.which('node')
    if not node:
        raise ZentrError('Drop requires Node.js 20.11 or newer. Install Node.js, then retry.')
    version = subprocess.run([node, '--version'], capture_output=True, text=True, check=True).stdout.strip()
    if tuple(map(int, version.lstrip('v').split('.')[:2])) < (20, 11):
        raise ZentrError('Drop requires Node.js 20.11 or newer.')
    script = Path(__file__).parent / 'vendor' / 'drop' / 'drop.mjs'
    env = os.environ.copy()
    # Account credentials have no audience in the anonymous Drop API.
    env.pop('ZENTR_ACCESS_TOKEN', None)
    return subprocess.call([node, str(script), *(args or ['help'])], env=env)


def parser():
    p = argparse.ArgumentParser(prog='zentr', description='Your terminal companion for zentr.dev.',
        epilog='Examples: zentr --login | zentr status | zentr drop upload photo.png')
    p.add_argument('--version', action='version', version=f'zentr {__version__}')
    modes = p.add_mutually_exclusive_group()
    modes.add_argument('--login', action='store_true', help='Sign in through your browser')
    modes.add_argument('--logout', action='store_true', help='Remove your local sign-in session')
    p.add_argument('--json', action='store_true', help='JSON output (place before command; excludes bundled Drop)')
    p.add_argument('--timeout', type=float, default=60, help='HTTP timeout in seconds (default: 60; excludes Drop)')
    sub = p.add_subparsers(dest='command')
    sub.add_parser('ui', aliases=['tui'], help='Open the interactive terminal interface')
    services = sub.add_parser('services', help='List the live Zentr project registry')
    services.add_argument('query', nargs='?', default='', help='Filter names')
    status = sub.add_parser('status', help='Service health and uptime')
    status.add_argument('service', nargs='?', help='Filter by name or ID')
    op = sub.add_parser('open', help='Open a registered service in your browser')
    op.add_argument('service', nargs='?')
    docs = sub.add_parser('docs', help='Open Zentr documentation')
    docs.add_argument('project', nargs='?')
    sub.add_parser('whoami', help='Show your signed-in account')
    auth_parser = sub.add_parser('auth', help='Sign-in and identity commands')
    auth_parser.set_defaults(group_parser=auth_parser)
    ac = auth_parser.add_subparsers(dest='auth_command')
    for name in ('login', 'logout', 'whoami', 'discovery'):
        ac.add_parser(name)
    drop = sub.add_parser('drop', help='Bundled Drop CLI: upload, text, get, status, shorten', add_help=False)
    drop.description = 'Commands: upload <file...>, text [message], get <URL> [-o folder], status <code>, shorten <URL>, help'
    drop.set_defaults(group_parser=drop)
    drop.add_argument('-h', '--help', action='store_true', dest='drop_help')
    drop.add_argument('args', nargs=argparse.REMAINDER)
    convert_parser = sub.add_parser('convert', help='Server-side file conversion')
    convert_parser.set_defaults(group_parser=convert_parser)
    cv = convert_parser.add_subparsers(dest='convert_command')
    cv.add_parser('formats', help='List currently available conversions')
    run = cv.add_parser('file', help='Upload and convert a file')
    run.add_argument('input', nargs='?')
    run.add_argument('--to', help='Conversion ID from convert formats')
    run.add_argument('-o', '--output', help='New destination file; never overwritten')
    run.add_argument('--options', default='{}', help='Converter options as a JSON object')

    hosting = sub.add_parser('hosting', help='Zentr Hosting: websites, ZIP releases and usage')
    hosting.set_defaults(group_parser=hosting)
    hg = hosting.add_subparsers(dest='hosting_command')
    hg.add_parser('list', help='List your website projects')
    create = hg.add_parser('create', help='Create a static website project')
    create.add_argument('name', nargs='?')
    create.add_argument('--slug', help='Address prefix, as in my-site.app.zentr.dev')
    create.add_argument('--framework', default='html', choices=('html', 'vite', 'react', 'vue', 'svelte', 'astro'))
    create.add_argument('--build-command', default='', help='Build command for source projects')
    create.add_argument('--output-directory', default='dist', help='Built website directory')
    deploy = hg.add_parser('deploy', help='Upload a ZIP and create a release')
    deploy.add_argument('project', nargs='?')
    deploy.add_argument('archive', nargs='?', help='ZIP containing index.html at its root')
    deploy.add_argument('--source', action='store_true', help='Build the ZIP with the isolated npm builder')
    releases = hg.add_parser('deployments', help='Release history for a project')
    releases.add_argument('project', nargs='?')
    logs = hg.add_parser('logs', help='Show a release log')
    logs.add_argument('deployment', nargs='?')
    logs.add_argument('--severity', choices=('', 'info', 'error'), default='')
    logs.add_argument('--search', default='')
    rollback = hg.add_parser('rollback', help='Restore an earlier live release')
    rollback.add_argument('deployment', nargs='?')
    for command_name, help_text in (('pause', 'Pause delivery'), ('resume', 'Resume delivery'),
                                    ('open', 'Open a website')):
        command = hg.add_parser(command_name, help=help_text)
        command.add_argument('project', nargs='?')
    delete = hg.add_parser('delete', help='Delete a project (requires its exact address)')
    delete.add_argument('project', nargs='?')
    delete.add_argument('--confirm', help='Project address, required to delete')
    hg.add_parser('usage', help='Account bandwidth and request usage')
    return p


def main(argv=None, *, interactive=True):
    argv = list(sys.argv[1:] if argv is None else argv)
    # Accept the flag-style upload spelling without changing file arguments.
    index = 0
    while index < len(argv):
        if argv[index] == '--timeout':
            index += 2
        elif argv[index] == '--json' or argv[index].startswith('--timeout='):
            index += 1
        else:
            break
    if argv[index:index + 2] == ['drop', '--upload']:
        argv[index + 1] = 'upload'
    p = parser()
    args = p.parse_args(argv)
    if args.command and (args.login or args.logout):
        p.error('--login and --logout must be used without a subcommand')
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        p.error('--timeout must be a positive finite number')
    try:
        can_prompt = (interactive and not args.json and sys.stdin.isatty() and sys.stdout.isatty()
                      and os.environ.get('TERM') != 'dumb')
        runner = lambda values: main(values, interactive=False)
        interactive_default = (args.command is None and not args.login and not args.logout and can_prompt)
        if args.command in ('ui', 'tui') or interactive_default:
            if args.json:
                raise ZentrError('The terminal UI does not support --json. Use a service command instead.')
            if not can_prompt:
                p.print_help()
                return 0
            from .tui import launch
            return launch(runner, timeout=args.timeout)
        empty_group = ((args.command == 'auth' and not args.auth_command)
                       or (args.command == 'convert' and not args.convert_command)
                       or (args.command == 'hosting' and not args.hosting_command)
                       or (args.command == 'drop' and not args.args and not args.drop_help))
        section = {'auth': 'account'}.get(args.command, args.command)
        browse_menu = ((args.command == 'status' and not args.service)
                       or (args.command == 'services' and not args.query)
                       or (args.command == 'docs' and not args.project))
        if can_prompt and (empty_group or browse_menu):
            from .tui import launch
            return launch(runner, timeout=args.timeout, section=section)
        if args.command == 'hosting' and not args.hosting_command:
            args.hosting_command = 'list'
        elif empty_group:
            args.group_parser.print_help()
            return 0
        if args.command == 'open' and not args.service:
            if not can_prompt:
                p.error('open requires a service name; run zentr services to list names')
            from .tui import ask
            args.service = ask('Open service', 'Service name:')
            if args.service is None:
                return 0
        if args.command == 'convert' and args.convert_command == 'file':
            fields = [('input', 'Input file path (Tab completes paths):', True),
                      ('to', 'Conversion ID (run zentr convert formats to list IDs):', False),
                      ('output', 'New output file path:', True)]
            missing = [name for name, _, _ in fields if not getattr(args, name)]
            if missing and not can_prompt:
                p.error('convert file requires an input file, --to and --output')
            for name, label, is_path in fields:
                if not getattr(args, name):
                    from .tui import ask
                    value = ask('Convert / ' + name, label, path=is_path)
                    if value is None:
                        return 0
                    setattr(args, name, value)
        if args.command == 'drop':
            if args.json:
                raise ZentrError('Bundled Drop has its own output format; omit --json.')
            if can_prompt and len(args.args) == 1 and args.args[0] in ('upload', 'text', 'get', 'status', 'shorten'):
                from .tui import ask
                operation = args.args[0]
                labels = {'upload': 'File path (Tab completes paths):', 'text': 'Text to encrypt and share:',
                          'get': 'Full direct Drop URL, including #key:', 'status': 'Drop code or full URL:',
                          'shorten': 'HTTP(S) URL to shorten:'}
                value = ask('Drop / ' + operation, labels[operation], path=operation == 'upload')
                if value is None:
                    return 0
                args.args.append(value)
                if operation == 'get':
                    destination = ask('Drop / destination', 'Destination directory (use . for current folder):', path=True)
                    if destination is None:
                        return 0
                    args.args.extend(['-o', destination])
            return run_drop(['help'] if args.drop_help else args.args)
        if args.command == 'hosting':
            action = args.hosting_command or 'list'
            from .tui import ask
            if action == 'create':
                if not args.name:
                    if not can_prompt:
                        p.error('hosting create requires a project name')
                    args.name = ask('Hosting / new project', 'Project name:')
                    if args.name is None:
                        return 0
                if not args.slug:
                    args.slug = slugify(args.name)
                    if can_prompt:
                        value = ask('Hosting / address', f'Address prefix (default {args.slug}):')
                        if value is None:
                            return 0
                        if value.strip():
                            args.slug = value.strip()
            if action == 'deploy':
                if not args.project:
                    if not can_prompt:
                        p.error('hosting deploy requires a project and a ZIP')
                    args.project = ask('Hosting / deploy', 'Project name or address:')
                    if args.project is None:
                        return 0
                if not args.archive:
                    if not can_prompt:
                        p.error('hosting deploy requires a ZIP archive')
                    args.archive = ask('Hosting / deploy', 'Website ZIP (Tab completes paths):', path=True)
                    if args.archive is None:
                        return 0
            if action in ('deployments', 'pause', 'resume', 'open', 'delete') and not args.project:
                if not can_prompt:
                    p.error(f'hosting {action} requires a project')
                args.project = ask(f'Hosting / {action}', 'Project name or address:')
                if args.project is None:
                    return 0
            if action in ('logs', 'rollback') and not args.deployment:
                if not can_prompt:
                    p.error(f'hosting {action} requires a release ID')
                args.deployment = ask(f'Hosting / {action}', 'Release ID (run zentr hosting deployments <project>):')
                if args.deployment is None:
                    return 0
        with Client(timeout=args.timeout) as client:
            action = getattr(args, 'auth_command', None)
            if args.login or action == 'login':
                profile = auth.login(client, announce=lambda s: print(s, file=sys.stderr))
                emit(profile if args.json else 'Signed in as ' + profile.get('name', profile['sub']), args.json)
            elif args.logout or action == 'logout':
                auth.logout()
                emit({'signed_in': False} if args.json else 'Local session removed. Browser sign-in is unchanged.', args.json)
            elif args.command == 'whoami' or action == 'whoami':
                emit(auth.whoami(client), args.json)
            elif action == 'discovery':
                emit(auth.discovery(client), True)
            elif args.command == 'services':
                rows = [r for r in client.services() if args.query.lower() in r['name'].lower()]
                if args.json:
                    emit(rows, True)
                else:
                    table([['SERVICE', 'URL']] + [[r['name'], r['url']] for r in rows])
            elif args.command == 'status':
                data = client.status()
                services = data['services']
                if args.service:
                    services = [r for r in services if args.service.lower() in (r['name'].lower(), r['id'].lower())]
                    if not services:
                        raise ZentrError('Service not found in status data.')
                if args.json:
                    emit({**data, 'services': services}, True)
                else:
                    emit(f"Overall: {data['overall']} | Updated: {data['updatedAt']}")
                    table([['SERVICE', 'STATE', 'LATENCY', 'UPTIME / 24H']] + [
                        [r['name'], 'UP' if r['up'] else 'DOWN', f"{r.get('latencyMs', '?')} ms", f"{r.get('uptime24h', '?')}%"] for r in services])
                return 0 if data.get('available', True) and all(r['up'] for r in services) else 1
            elif args.command in ('open', 'docs'):
                if args.command == 'docs':
                    if args.project and not all(c.isalnum() or c == '-' for c in args.project):
                        raise ZentrError('Use a project slug such as drop or convert.')
                    url = 'https://docs.zentr.dev' + ('/projects/' + args.project if args.project else '')
                else:
                    matches = [r for r in client.services() if r['name'].lower() == args.service.lower()]
                    if not matches:
                        raise ZentrError('Unknown service. Run zentr services.')
                    url = matches[0]['url']
                if not webbrowser.open(url):
                    raise ZentrError(f'Could not open a browser. Open {url}')
                emit({'url': url} if args.json else url, args.json)
            elif args.command == 'convert':
                if args.convert_command == 'formats':
                    caps = client.capabilities()
                    if args.json:
                        emit(caps, True)
                    else:
                        table([['CONVERSION', 'AVAILABLE']] + [[k, 'yes' if v else 'no'] for k, v in caps.items()])
                else:
                    options = json.loads(args.options)
                    if not isinstance(options, dict):
                        raise ZentrError('--options must be a JSON object.')
                    emit(client.convert(args.input, args.to, args.output, options), args.json)
            elif args.command == 'hosting':
                token = auth.access_token()
                action = args.hosting_command or 'list'
                if action == 'list':
                    projects = client.hosting_projects(token)
                    if args.json:
                        emit(projects, True)
                    elif not projects:
                        emit('No Hosting projects yet. Create one with zentr hosting create <name>.')
                    else:
                        table([['PROJECT', 'ADDRESS', 'STATE', 'SOURCE']] + [
                            [p.get('name', '?'), p.get('hostname') or f"{p.get('slug', '?')}.app.zentr.dev",
                             hosting_state(p), 'GitHub' if p.get('sourceType') == 'github' else 'ZIP']
                            for p in projects])
                elif action == 'create':
                    project = client.hosting_create(token, args.name, args.slug,
                                                    framework=args.framework,
                                                    build_command=args.build_command,
                                                    output_directory=args.output_directory)
                    if args.json:
                        emit(project, True)
                    else:
                        address = project.get('hostname') or args.slug + '.app.zentr.dev'
                        emit(f"Created {project.get('name', args.name)} · https://{address}")
                        emit('Upload a ZIP with: zentr hosting deploy '
                             + str(project.get('slug') or args.slug) + ' site.zip')
                elif action == 'deploy':
                    project = client.hosting_project(token, args.project)
                    result = client.hosting_deploy(token, project['id'], args.archive, source=args.source)
                    if args.json:
                        emit(result, True)
                    else:
                        release = result.get('deploymentId') if isinstance(result, dict) else None
                        deployment = result.get('deployment') if isinstance(result, dict) else None
                        if not release and isinstance(deployment, dict):
                            release = deployment.get('id')
                        if release:
                            emit(f"Release {str(release)[:8]} queued for {project.get('name', args.project)}.")
                        else:
                            emit(f"Upload accepted for {project.get('name', args.project)}.")
                        emit('Follow it with: zentr hosting deployments '
                             + str(project.get('slug') or args.project))
                elif action == 'deployments':
                    project = client.hosting_project(token, args.project)
                    rows = client.hosting_deployments(token, project['id'])
                    if args.json:
                        emit(rows, True)
                    elif not rows:
                        emit('No releases yet. Upload one with zentr hosting deploy.')
                    else:
                        table([['RELEASE', 'STATE', 'CREATED (UTC)', 'SOURCE', 'FILES']] + [
                            [str(row.get('id', ''))[:8],
                             'active' if row.get('active') else str(row.get('status', '?')),
                             when(row.get('createdAt')),
                             'GitHub' if row.get('sourceType') == 'github' else 'ZIP',
                             str(row.get('fileCount', '?'))] for row in rows])
                elif action == 'logs':
                    rows = client.hosting_logs(token, args.deployment, args.severity, args.search)
                    if args.json:
                        emit(rows, True)
                    elif not rows:
                        emit('No matching log messages.')
                    else:
                        for row in rows:
                            stage = clean(row.get('stage', '?'))[:12]
                            emit(f"{when(row.get('timestamp'))}  {stage:<12}  {clean(row.get('message', ''))}")
                elif action == 'rollback':
                    result = client.hosting_rollback(token, args.deployment)
                    if args.json:
                        emit(result, True)
                    else:
                        emit('Restore queued. The current website stays live until the release is ready.')
                elif action in ('pause', 'resume'):
                    project = client.hosting_project(token, args.project)
                    result = client.hosting_pause(token, project['id'], paused=action == 'pause')
                    if args.json:
                        emit(result, True)
                    else:
                        emit(('Paused ' if action == 'pause' else 'Resumed ')
                             + str(project.get('name', args.project)) + '.')
                elif action == 'delete':
                    project = client.hosting_project(token, args.project)
                    if not args.confirm:
                        if not can_prompt:
                            p.error('hosting delete requires --confirm <project address>')
                        args.confirm = ask('Hosting / delete',
                                           f'Type {project.get("slug")} to confirm deletion:')
                        if args.confirm is None:
                            return 0
                    if args.confirm != project.get('slug'):
                        raise ZentrError('Deletion confirmation must match the project address exactly.')
                    result = client.hosting_delete(token, project['id'], args.confirm)
                    if args.json:
                        emit(result, True)
                    else:
                        emit(f"Deleted {project.get('name', args.project)}. Its address is held for 30 days.")
                elif action == 'open':
                    project = client.hosting_project(token, args.project)
                    url = project.get('publicUrl')
                    if not isinstance(url, str):
                        url = 'https://hosting.zentr.dev/hosting/projects/' + project['id']
                    if not webbrowser.open(url):
                        raise ZentrError(f'Could not open a browser. Open {url}')
                    emit({'url': url} if args.json else url, args.json)
                elif action == 'usage':
                    usage = client.hosting_usage(token)
                    limits = usage.get('limits') if isinstance(usage.get('limits'), dict) else {}
                    if args.json:
                        emit(usage, True)
                    else:
                        emit(f"Bandwidth: {size_label(usage.get('bandwidthBytes'))} of "
                             f"{size_label(limits.get('bandwidthBytes'))} this month")
                        emit(f"Requests:  {int(usage.get('requests') or 0):,} of "
                             f"{int(limits.get('requests') or 0):,} this month")
                        if limits.get('promotionalBytes'):
                            emit(f"Includes a {size_label(limits['promotionalBytes'])} custom-domain promotion.")
                else:
                    p.error('Unknown hosting command. Run zentr hosting --help.')
            else:
                p.print_help()
        return 0
    except BrokenPipeError:
        return 0
    except (ZentrError, OSError, ValueError, httpx.HTTPError, subprocess.SubprocessError) as exc:
        message = ('Network request failed. Check your connection or try a longer --timeout.'
                   if isinstance(exc, httpx.HTTPError) else str(exc))
        if args.json:
            print(json.dumps({'error': message}), file=sys.stderr)
        else:
            print('zentr: ' + clean(message), file=sys.stderr)
        return 1
    except (KeyError, TypeError) as exc:
        print('zentr: Unexpected service response; update the CLI or retry later.', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('zentr: Cancelled.', file=sys.stderr)
        return 130
