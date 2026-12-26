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
    try {
        const client = new Gio.SocketClient();
        const addr = Gio.UnixSocketAddress.new(SOCK_PATH);
        const conn = client.connect(addr, null);
        const out = conn.get_output_stream();
        const bytes = new TextEncoder().encode(`${cmd}\n`);
        out.write_all(bytes, null);
        out.flush(null);
        conn.close(null);
        return true;
    } catch (_e) {
        if (autoStart) {
            const bin = GLib.file_test(ORCH_BIN, GLib.FileTest.IS_EXECUTABLE)
                ? ORCH_BIN
                : (GLib.file_test(NODE_BIN, GLib.FileTest.IS_EXECUTABLE) ? NODE_BIN : null);
            if (bin) {
                GLib.spawn_command_line_async(`${bin} --no-pill`);
            }
        }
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

        this._addHeader('ORCHESTRATOR');
        this._addItem('  Graph View (On Top)', 'toggle_orch_graph', true);
        this._addItem('  Inspection & Setup', 'toggle_orch_inspect', true);
        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        this._addHeader('WORKER NODE');
        this._addItem('  Graph View (On Top)', 'toggle_node_graph', true);
        this._addItem('  Inspection & Setup', 'toggle_node_inspect', true);
        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        this._addItem('Refresh All', 'refresh_all', false);
        this._addItem('Stop Active Run', 'stop_run', false);
        this._addItem('Hide All', 'hide_all', false);
        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        this._addItem('Quit Fleet-Control', 'quit', false);
    }

    _addHeader(text) {
        const hdr = new PopupMenu.PopupMenuItem(text, {reactive: false, can_focus: false});
        hdr.label.style_class = 'popup-subtitle-menu-item';
        this.menu.addMenuItem(hdr);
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
        Main.panel.addToStatusArea('fleet-control', this._indicator, 0, 'right');
    }

    disable() {
        if (this._indicator) {
            this._indicator.destroy();
            this._indicator = null;
        }
    }
}
