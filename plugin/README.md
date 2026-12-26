# Opinionated AI Shell Plugin

Companion Omarchy bar widget (`io.github.techluddite.opinionated`) for monitoring registered Opinionated AI dual-DB packs (`upstream.db` + `local.db`), checking for upstream updates on click or an opt-in interval, and launching the `Opinionated AI` desktop app.

## Install Locally

From the repository root:

```sh
rm -rf ~/.config/omarchy/plugins/io.github.techluddite.opinionated
cp -a plugin ~/.config/omarchy/plugins/io.github.techluddite.opinionated
omarchy plugin validate ~/.config/omarchy/plugins/io.github.techluddite.opinionated
omarchy bar put io.github.techluddite.opinionated --section right
```

When updating an already-loaded plugin on disk, restart the shell so QML reloads cached components (`reloadPlugins` does not clear the QML component cache in current Omarchy builds):

```sh
omarchy-restart-shell
```

## Behavior

- **Bar icon:** Material Design database glyph tinted by worst health across all registered packs and local skill drift (neutral when healthy, accent when an upstream update, rebuild, or external skill drift is pending, urgent if an install or hash check fails).
- **Left click:** opens the `KeyboardPanel` status popup (supports outside-click, multi-monitor, and `Escape` dismissal, with `Style.space(500)` width and wrapping cards) listing every registered pack with corpus count, active local count, installed versus expected router count, short upstream SHA and update state string when checked, a clickable external skill-drift banner when observed skills, imported sources, or displaced slots changed (opening `opinionated --tab drift`), opt-in auto-check interval (`Off`, `30m`, `6h`, `24h`, stored in SQLite `plugin-prefs.db`, disabled by default), manual **Check updates**, and direct launch into `Opinionated AI` (`opinionated`) or `opinionated --pack "$PACK_ID"`.
- **Right click:** refreshes local status immediately.

## Disable or Remove

Disable the plugin without deleting it, or remove it from `~/.config/omarchy/plugins/`:

```sh
omarchy plugin disable io.github.techluddite.opinionated
omarchy plugin remove io.github.techluddite.opinionated
```

See [the repository README](../README.md) and [app/README.md](../app/README.md) for the dual-DB runtime and desktop application details.
