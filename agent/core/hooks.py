"""Bound SDK file tools to task files; this is an SDK policy, not an OS sandbox."""
from pathlib import Path
import re
from claude_agent_sdk import HookMatcher

from agent.core.code_aci import resolve_safe_path


def _relative_pattern(value):
    if not isinstance(value, str):
        return False
    path = Path(value)
    return not path.is_absolute() and '..' not in path.parts


def _within(path, root):
    return path.resolve().is_relative_to(root)


def make_hooks(ctx, *, role, allowed_root, mcp_tools=(), write_allowed=None):
    root = Path(allowed_root).resolve()
    reads = {'Read', 'Grep', 'Glob'}
    writes = {'Write', 'Edit'} if role == 'fix' else set()
    # output_format injects this reply-only tool even when tools=[] in SDK.
    permitted = reads | writes | set(mcp_tools) | {'StructuredOutput'}
    known_skills = set()
    if role == 'diagnose':
        for skill in (root / '.claude' / 'skills').glob('*/SKILL.md'):
            if _within(skill, root):
                known_skills.add(skill.parent.name)
                text = skill.read_text(encoding='utf-8')
                if text.startswith('---'):
                    header = text.split('---', 2)[1]
                    declared = re.search(r"(?m)^name:\s*['\"]?([a-zA-Z0-9_-]+)['\"]?\s*$", header)
                    if declared:
                        known_skills.add(declared.group(1))
        if known_skills:
            permitted.add('Skill')

    def write_denial(name: str, path: Path, resolved: Path, content: object) -> str | None:
        """Keep legacy edits available only when the ACI editor is disabled."""
        relative = resolved.relative_to(root)
        if any(part in {'.git', '.claude'} for part in relative.parts):
            return 'protected_metadata'
        if write_allowed is not None and not write_allowed(relative.as_posix()):
            return 'protected_or_unapproved_path'
        if 'mcp__fix__edit' not in permitted:
            return None
        # Check the supplied path as well as its destination, including symlink parents.
        resolve_safe_path(root, path.relative_to(root).as_posix())
        if name != 'Write' or resolved.exists() or not isinstance(content, str):
            return 'use_mcp_edit'
        if resolved.suffix == '.py':
            try:
                compile(content.encode('utf-8'), str(resolved), 'exec', dont_inherit=True)
            except (SyntaxError, ValueError, RecursionError):
                return 'syntax_error'
        return None

    async def before(data, tool_use_id, _context):
        name = data.get('tool_name', '')
        args = data.get('tool_input')
        allowed = isinstance(name, str) and name in permitted and isinstance(args, dict)
        reason = 'tool_not_permitted'
        try:
            if allowed and name in reads | writes:
                raw = args.get('file_path') if name in {'Read', 'Write', 'Edit'} else args.get('path', '.')
                allowed = isinstance(raw, str) and bool(raw)
                if allowed:
                    path = Path(raw)
                    path = root / path if not path.is_absolute() else path
                    resolved = path.resolve()
                    allowed = resolved.is_relative_to(root)
                    reason = 'path_outside_task'
                    if allowed and name in writes:
                        reason = write_denial(name, path, resolved, args.get('content'))
                        allowed = reason is None
                    if allowed and name in {'Grep', 'Glob'} and resolved.is_dir():
                        # Do not depend on whether a particular CLI version follows
                        # symlinks while recursively scanning a directory.
                        allowed = not any(p.is_symlink() and not _within(p, root)
                                          for p in resolved.rglob('*'))
                        reason = 'escaping_symlink'
                if allowed and name == 'Glob':
                    allowed = bool(args.get('pattern')) and _relative_pattern(args['pattern'])
                    reason = 'invalid_glob'
                if allowed and name == 'Grep' and 'glob' in args:
                    allowed = _relative_pattern(args['glob'])
                    reason = 'invalid_glob'
            elif allowed and name == 'Skill':
                allowed = args.get('skill') in known_skills
                reason = 'unknown_skill'
        except (OSError, RuntimeError, TypeError, ValueError):
            allowed, reason = False, 'invalid_path_or_arguments'
        decision = 'allow' if allowed else 'deny'
        ctx.emit('tool_permission', role=role, tool_use_id=tool_use_id,
                 tool=name, decision=decision, reason=None if allowed else reason)
        return {'hookSpecificOutput': {'hookEventName': 'PreToolUse',
                'permissionDecision': decision,
                'permissionDecisionReason': 'task-scoped tool' if allowed else reason}}

    return {'PreToolUse': [HookMatcher(hooks=[before])]}


async def guard_diagnose_ops(data, tool_use_id, context):
    """Legacy callers fail closed; mutations require the controlled MCP tool."""
    return {'hookSpecificOutput': {'hookEventName': 'PreToolUse',
            'permissionDecision': 'deny', 'permissionDecisionReason': 'use task-scoped MCP tools'}}


deny_online_ops = guard_diagnose_ops
