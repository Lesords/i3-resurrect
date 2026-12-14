import json
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import i3ipc

from . import treeutils
from . import util


def save(workspace, numeric, directory, profile, swallow_criteria):
    """
    Save an i3 workspace layout to a file.
    """
    workspace_id = util.filename_filter(workspace)
    filename = f"workspace_{workspace_id}_layout.json"
    if profile is not None:
        filename = f"{profile}_layout.json"
    layout_file = Path(directory) / filename

    workspace_tree = treeutils.get_workspace_tree(workspace, numeric)

    with layout_file.open("w") as f:
        # Build new workspace tree suitable for restoring and write it to a
        # file.
        f.write(
            json.dumps(
                build_layout(workspace_tree, swallow_criteria),
                indent=2,
            )
        )


def read(workspace, directory, profile):
    """
    Read saved layout file.
    """
    workspace_id = util.filename_filter(workspace)
    filename = f"workspace_{workspace_id}_layout.json"
    if profile is not None:
        filename = f"{profile}_layout.json"
    layout_file = Path(directory) / filename

    layout = None
    try:
        layout = json.loads(layout_file.read_text())
    except FileNotFoundError:
        if profile is not None:
            util.eprint(f'Could not find saved layout for profile "{profile}"')
        else:
            util.eprint('Could not find saved layout for workspace "{workspace}"')
        sys.exit(1)
    return layout


def restore(workspace_name, layout, i3=None):
    """
    Restore an i3 workspace layout.
    """
    if layout == {}:
        return
    window_ids = []
    placeholder_window_ids = []

    # Get ids of all placeholder or normal windows in workspace.
    ws = treeutils.get_workspace_tree(workspace_name, False)
    windows = treeutils.get_leaves(ws)
    for con in windows:
        window_id = con["window"]
        if is_placeholder(con):
            # If window is a placeholder, add it to list of placeholder
            # windows.
            placeholder_window_ids.append(window_id)
        else:
            # Otherwise, add it to the list of regular windows.
            window_ids.append(window_id)

    # Unmap all non-placeholder windows in workspace.
    for window_id in window_ids:
        xdo_unmap_window(window_id)

    # Remove any remaining placeholder windows in workspace so that we don't
    # have duplicates.
    for window_id in placeholder_window_ids:
        xdo_kill_window(window_id)

    if i3 is None:
        i3 = i3ipc.Connection()

    try:
        # Move workspace to its original output before creating placeholders,
        # since criteria matches silently fail on an empty workspace.
        if "output" in layout:
            i3.command(f'move workspace to output "{layout["output"]}"')
            # The output move swaps workspaces across outputs and can leave
            # focus on a workspace other than ours, while the layout command
            # and append_layout below act on the *current* workspace.
            # Re-assert ours so placeholders are never appended elsewhere.
            i3.command(
                f'workspace --no-auto-back-and-forth "{workspace_name}"'
            )

        # append_layout can only insert nodes so we must separately change the
        # layout mode of the workspace node.
        ws_layout_mode = layout.get("layout", "default")
        workspace_node = None
        for output in i3.get_tree().nodes:
            for content in output.nodes:
                for ws in content.nodes:
                    if ws.type == "workspace" and ws.name == workspace_name:
                        workspace_node = ws
        if workspace_node is not None:
            workspace_node.command(f"layout {ws_layout_mode}")

        # We don't want to pass the whole layout file because we don't want to
        # append a new workspace. append_layout requires a file path so we must
        # extract the part of the json that we want and store it in a tempfile.
        restorable_layout = layout.get("nodes", []) + layout.get("floating_nodes", [])
        restorable_layout_file = tempfile.NamedTemporaryFile(
            mode="w",
            prefix="i3-resurrect_",
        )
        restorable_layout_file.write(json.dumps(restorable_layout))
        restorable_layout_file.flush()

        # Create fresh placeholder windows by appending layout to workspace.
        i3.command(f"append_layout {restorable_layout_file.name}")

        # Delete tempfile.
        restorable_layout_file.close()
    except Exception as e:
        util.eprint(
            "Error occurred restoring workspace layout. Note that if the layout was saved by a "
            "version prior to 1.4.0 it must be recreated."
        )
        util.eprint(str(e))
    finally:
        # Map all unmapped windows. We use finally because we don't want the
        # user to lose their windows no matter what.
        for window_id in window_ids:
            xdo_map_window(window_id)


def build_layout(tree, swallow):
    """
    Builds a restorable layout tree with basic Python data structures which are
    JSON serialisable.
    """
    processed = treeutils.process_node(tree, swallow)
    return processed


def get_unfilled_placeholders(workspace_name, i3):
    """Return the workspace's not-yet-swallowed placeholder windows."""
    return [
        leaf
        for leaf in i3.get_tree().leaves()
        if leaf.workspace() is not None
        and leaf.workspace().name == workspace_name
        and leaf.window is not None
        and leaf.ipc_data.get("swallows") not in (None, [])
    ]


def wait_for_swallow(workspace_name, expected, i3, timeout=15):
    """
    Wait until the workspace's placeholders are swallowed, keeping restore
    serialized per workspace.  Returns any placeholders left unfilled after
    the timeout so the caller can clean them up.
    """
    initial = get_unfilled_placeholders(workspace_name, i3)
    if expected > 0 and not initial:
        util.eprint(
            f'Warning: programs were launched for workspace "{workspace_name}" '
            "but no placeholders were found on it; the layout may have been "
            "appended to another workspace."
        )
    expected = min(expected, len(initial))
    deadline = time.time() + timeout
    while True:
        unfilled = get_unfilled_placeholders(workspace_name, i3)
        if len(initial) - len(unfilled) >= expected:
            break
        if time.time() >= deadline:
            break
        time.sleep(0.25)
    return get_unfilled_placeholders(workspace_name, i3)


def wait_for_scratchpad(layout, expected, i3, timeout=15):
    """
    Wait for new windows on the workspace that was focused when this function
    was called, matching the scratchpad's swallow criteria, and move them into
    the scratchpad, ignoring already-open windows.

    Returns the number of windows moved.
    """
    criteria = []

    def walk(con):
        criteria.extend(con.get("swallows", []))
        for node in con.get("nodes", []) + con.get("floating_nodes", []):
            walk(node)

    walk(layout)
    if not criteria or expected <= 0:
        return 0

    existing = {leaf.window for leaf in i3.get_tree().leaves() if leaf.window is not None}
    # Scratchpad programs are launched on the currently focused workspace, so
    # only harvest new windows there and leave windows opened elsewhere alone.
    home_ws = i3.get_tree().find_focused().workspace().name
    moved = 0
    deadline = time.time() + timeout
    while moved < expected:
        for leaf in i3.get_tree().leaves():
            if leaf.window is None or leaf.window in existing:
                continue
            ws = leaf.workspace()
            if ws is None or ws.name != home_ws:
                continue
            props = leaf.ipc_data.get("window_properties", {}) or {}
            if not any(
                all(re.match(pattern, props.get(key, "")) for key, pattern in rule.items())
                for rule in criteria
            ):
                continue
            i3.command(f"[con_id={leaf.id}] move scratchpad")
            existing.add(leaf.window)
            moved += 1
        if moved < expected:
            if time.time() >= deadline:
                break
            time.sleep(0.25)
    return moved


def is_placeholder(container):
    """
    Check if a container is a placeholder window.

    Args:
        container: The container to check.
    """
    return container["swallows"] not in [[], None]


def xdo_unmap_window(window_id):
    command = shlex.split(f"xdotool windowunmap {window_id}")
    subprocess.call(
        command,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
    )


def xdo_map_window(window_id):
    command = shlex.split(f"xdotool windowmap {window_id}")
    subprocess.call(
        command,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
    )


def xdo_kill_window(window_id):
    command = shlex.split(f"xdotool windowkill {window_id}")
    subprocess.call(
        command,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
    )
