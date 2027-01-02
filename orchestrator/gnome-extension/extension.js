import GLib from 'gi://GLib';
import Gio from 'gi://Gio';
import GObject from 'gi://GObject';
import St from 'gi://St';
import Clutter from 'gi://Clutter';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const SOCK_PATH = GLib.build_filenamev([GLib.get_home_dir(), '.cache', 'fleet-control.sock']);
const ORCH_BIN = GLib.build_filenamev([GLib.get_home_dir(), '.local', 'bin', 'fleet-ui']);
const NODE_BIN = GLib.build_filenamev([GLib.get_home_dir(), '.local', 'bin', 'node-setup']);

function sendFleetCmd(cmd, autoStart = false) {
    const startFallback = () => {
        if (!autoStart)
            return;
        try {
            const pendingPath = GLib.build_filenamev([GLib.get_home_dir(), '.cache', 'fleet-control.pending']);
            GLib.file_set_contents(pendingPath, `${cmd}\n`);
        } catch (_w) {}
        const bin = GLib.file_test(ORCH_BIN, GLib.FileTest.IS_EXECUTABLE)
            ? ORCH_BIN
            : (GLib.file_test(NODE_BIN, GLib.FileTest.IS_EXECUTABLE) ? NODE_BIN : null);
        if (bin) {
            GLib.spawn_command_line_async(`${GLib.shell_quote(bin)} --no-pill`);
        }
    };

    try {
        const client = new Gio.SocketClient();
        const addr = Gio.UnixSocketAddress.new(SOCK_PATH);
        client.connect_async(addr, null, (_client, res) => {
            try {
                const conn = client.connect_finish(res);
                const out = conn.get_output_stream();
                const bytes = new TextEncoder().encode(`${cmd}\n`);
                out.write_all_async(bytes, GLib.PRIORITY_DEFAULT, null, (_out, wres) => {
                    try {
                        out.write_all_finish(wres);
                    } catch (_we) {
                        startFallback();
                    } finally {
                        try { conn.close(null); } catch (_ce) {}
                    }
                });
            } catch (_ce) {
                startFallback();
            }
        });
        return true;
    } catch (_e) {
        startFallback();
        return false;
    }
}

const FleetControlIndicator = GObject.registerClass(
class FleetControlIndicator extends PanelMenu.Button {
    _init() {
        super._init(0.0, 'Fleet-Control');

        const box = new St.BoxLayout({
            style_class: 'panel-status-menu-box fleet-control-box',
            y_align: Clutter.ActorAlign.CENTER,
        });
        this._dot = new St.Label({
            text: '●',
            style_class: 'fleet-control-dot',
            y_align: Clutter.ActorAlign.CENTER,
        });
        this._label = new St.Label({
            text: 'Fleet-Control',
            style_class: 'fleet-control-label',
            y_align: Clutter.ActorAlign.CENTER,
        });
        box.add_child(this._dot);
        box.add_child(this._label);
        this.add_child(box);

        this._addItem('1. Open Config', 'open_config', true);
        this._addItem('2. Plan', 'open_plan', true);
        this._addItem('3. Pipeline Board', 'open_pipeline_board', true);
        this._addItem('4. Graph View', 'open_graph', true);
        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        this._addItem('Refresh All', 'refresh_all', false);
        this._addItem('Stop Active Run', 'stop_run', false);
        this._addItem('Hide All', 'hide_all', false);
        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        this._addItem('Quit Fleet-Control', 'quit', false);
    }

    _addItem(title, cmd, autoStart) {
        const item = new PopupMenu.PopupMenuItem(title);
        item.connect('activate', () => sendFleetCmd(cmd, autoStart));
        this.menu.addMenuItem(item);
    }
});

const NodeControlIndicator = GObject.registerClass(
class NodeControlIndicator extends PanelMenu.Button {
    _init() {
        super._init(0.0, 'Node-Control');

        const box = new St.BoxLayout({
            style_class: 'panel-status-menu-box fleet-control-box',
            y_align: Clutter.ActorAlign.CENTER,
        });
        this._dot = new St.Label({
            text: '●',
            style_class: 'fleet-control-dot',
            y_align: Clutter.ActorAlign.CENTER,
        });
        this._label = new St.Label({
            text: 'Node-Control',
            style_class: 'fleet-control-label',
            y_align: Clutter.ActorAlign.CENTER,
        });
        box.add_child(this._dot);
        box.add_child(this._label);
        this.add_child(box);

        this._addItem('Node Graph View (On Top)', 'toggle_node_graph', true);
        this._addItem('Node Inspect Widget', 'toggle_node_inspect', true);
        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        this._addItem('Refresh Node', 'refresh_all', false);
        this._addItem('Hide All', 'hide_all', false);
    }

    _addItem(title, cmd, autoStart) {
        const item = new PopupMenu.PopupMenuItem(title);
        item.connect('activate', () => sendFleetCmd(cmd, autoStart));
        this.menu.addMenuItem(item);
    }
});

export default class FleetControlExtension extends Extension {
    enable() {
        this._indicator = new FleetControlIndicator();
        this._nodeIndicator = new NodeControlIndicator();
        Main.panel.addToStatusArea('fleet-control', this._indicator, 0, 'right');
        Main.panel.addToStatusArea('node-control', this._nodeIndicator, 1, 'left');
    }

    disable() {
        if (this._indicator) {
            this._indicator.destroy();
            this._indicator = null;
        }
        if (this._nodeIndicator) {
            this._nodeIndicator.destroy();
            this._nodeIndicator = null;
        }
    }
}
