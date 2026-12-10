"""Config explain's read-only gate follows the actual CLI argument parser."""
import json

import pytest

from tests.hermes_cli.config_explain.fixtures import (
    KEY,
)


@pytest.mark.parametrize('flags', [
    ('--model', 'foo'), ('--model=foo',), ('-m', 'foo'), ('-mfoo',),
    ('--provider', 'custom'), ('--provider=custom',),
    ('--pr=custom',), ('--pro=custom',),
    ('--pr=custom', '--profile', 'default'),
    ('--profile=default', '--pro=custom'),
    ('--model', 'foo', '--profile', 'default'),
    ('--profile', 'default', '--provider', 'custom'),
    ('-p', 'default', '-mfoo'), ('--profile=default', '--model=foo'),
    ('--',), ('--reasoning', 'high'), ('-w', '-mfoo'),
    ('--continue=session',), ('--continue', '--'),
    pytest.param(('--cpu-profile', 'trace'), id='cpu_profile_separate'),
    pytest.param(('--cp=trace',), id='cpu_profile_abbreviated_equals'),
])
def test_parser_supported_globals_remain_filesystem_readonly(config_explain_run, tmp_path, flags):
    from hermes_cli._parser import build_top_level_parser
    from hermes_cli.subcommands.config import build_config_parser

    clean = list(flags)
    for flag in ('--profile', '-p'):
        if flag in clean:
            index = clean.index(flag)
            del clean[index:index + 2]
    clean = [arg for arg in clean if not arg.startswith('--profile=')]
    parser, subs, _ = build_top_level_parser()
    build_config_parser(subs, cmd_config=lambda args: None)
    args = parser.parse_args([*clean, 'config', 'explain', KEY, '--json'])
    assert (args.command, args.config_command, args.key) == ('config', 'explain', KEY)
    proc, data = config_explain_run(tmp_path, flags=flags)
    assert proc.returncode == 0
    assert data['status'] == 'ok' and data['value'] is True


def test_gate_matches_systematic_actual_parser_prefixes():
    import contextlib
    import io
    from hermes_cli import _config_explain_argv
    from hermes_cli._parser import build_top_level_parser
    from hermes_cli.subcommands.config import build_config_parser

    parser, subs, _ = build_top_level_parser()
    build_config_parser(subs, cmd_config=lambda args: None)
    tail = ['config', 'explain', KEY, '--json']
    prefixes = [[], ['--'], ['-wmfoo'], ['-wsone'], ['-csession'],
                ['-w', '--continue', '--'], ['--skills=a', '-sb'],
                ['--model='], ['--model', '-2']]
    for action in parser._actions:
        for flag in action.option_strings:
            if flag.startswith('--') and action.dest not in {'help', 'version'}:
                for n in range(3, len(flag) + 1):
                    prefix = flag[:n]
                    prefixes.append([prefix] if action.nargs == 0 else [prefix + '=sample'])
    accepted, rejected, mismatches = [], [], []
    for prefix in prefixes:
        try:
            with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                args = parser.parse_args(prefix + tail)
        except SystemExit:
            rejected.append(prefix)
            assert _config_explain_argv(prefix + tail) is None, prefix
            continue
        assert (args.command, args.config_command) == ('config', 'explain')
        accepted.append(prefix)
        if _config_explain_argv(prefix + tail) != tail:
            mismatches.append(prefix)
    print(json.dumps({'accepted': len(accepted), 'rejected': len(rejected),
                      'mismatches': mismatches, 'accepted_prefixes': accepted}))
    assert not mismatches


def test_gate_matches_every_parser_global_option():
    from hermes_cli import _config_explain_argv
    from hermes_cli._parser import build_top_level_parser
    from hermes_cli.subcommands.config import build_config_parser

    parser, subs, _ = build_top_level_parser()
    build_config_parser(subs, cmd_config=lambda args: None)
    tail = ['config', 'explain', KEY, '--json']
    for action in parser._actions:
        if action.dest in {'help', 'version'}:
            continue
        for flag in action.option_strings:
            variants = [[flag]] if action.nargs == 0 else [[flag, 'sample'], [flag + '=sample']]
            if action.nargs == '?':
                variants.append([flag, '--'])
            for prefix in variants:
                args = parser.parse_args(prefix + tail)
                assert (args.command, args.config_command) == ('config', 'explain')
                assert _config_explain_argv(prefix + tail) == tail, prefix


@pytest.mark.parametrize('argv', [
    ['--unknown', 'config', 'explain'], ['--model'],
    ['--model', '--provider', 'config', 'explain'],
    ['--continue', 'config', 'explain'],
    ['--help', 'config', 'explain'], ['--version', 'config', 'explain'],
    ['chat', '--', 'config', 'explain'], ['config', 'set', 'config', 'explain'],
])
def test_gate_declines_unknown_malformed_or_other_commands(argv):
    from hermes_cli import _config_explain_argv
    assert _config_explain_argv(argv) is None


def test_classifier_does_not_treat_flag_value_as_command():
    from hermes_cli.config_explain_entry import is_explain_command
    assert is_explain_command(['config', 'explain', KEY, '--json'])
    assert not is_explain_command(['--model', 'config', 'explain', KEY])
    assert not is_explain_command(['chat', '-q', 'config', 'explain', KEY])
    assert not is_explain_command(['--provider', 'config', 'explain', KEY])
