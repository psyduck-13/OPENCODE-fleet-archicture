"""Application controller and entry point."""
import argparse
import csv
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
from PySide6 import QtCore as C, QtGui as G, QtWidgets as W, QtNetwork as N
from .core import Redactor, SharedState
from .registry import EndpointRegistry
from .backend import Backend
from .gui import STYLE, StatusView, ServiceView, ConsoleView, ActivityView, GraphView, WindowManager
from .gui_optimizations import GraphViewOptimized, StatusViewOptimized

ROOT=Path(__file__).resolve().parent.parent
DEFAULTS=dict(width=440,title_height=30,health_interval=5,idle_health_interval=15,active_health_interval=2,idle_graph_interval=5,graph_interval=1,engagement_weights=[.5,.3,.2],management={'i7':{'ssh_alias':'lenovo-i7','unit':'llm-colibri.service'},'i9':{'ssh_alias':'lenovo-i9','unit':'llm-colibri.service'},'gpu2':{'ssh_alias':'lenovo-gpu-2','unit':'llm-colibri.service'}})

class Controller(C.QObject):
    def __init__(self,app,config,data_dir,offline=False):
        super().__init__(); self.app=app; self.config=config; self.data_dir=Path(data_dir); self.extras=[]; self.stopping=False
        self.registry=EndpointRegistry(ROOT)
        self.state=SharedState(Redactor([e.credential for e in self.registry.endpoints.values()]))
        self.backend=Backend(self.registry,self.state,config,data_dir)
        # Create base views
        status_view = StatusView(self)
        service_view = ServiceView(self)
        console_view = ConsoleView(self)
        activity_view = ActivityView(self)
        work_pattern_graph = GraphView(self)
        
        # Wrap with optimized versions
        self.views = {
            'Status': StatusViewOptimized(status_view),
            'Service Control': service_view,
            'Workflow Console': console_view,
            'Activity': GraphViewOptimized(activity_view),
            'Work Pattern': GraphViewOptimized(work_pattern_graph),
        }
        
        # Also keep references to base views for compatibility
        self._base_views = {
            'Status': status_view,
            'Activity': activity_view,
            'Work Pattern': work_pattern_graph,
        }
        from .unified import UnifiedManager, STYLE as UNIFIED_STYLE
        app.setStyleSheet(UNIFIED_STYLE)
        self.manager=UnifiedManager(self,self.views,config,self.data_dir/'layout.json')
        self.tray=W.QSystemTrayIcon(self)
        pixmap=G.QPixmap(32,32); pixmap.fill(G.QColor('#58d8af')); self.tray.setIcon(G.QIcon(pixmap)); self.tray.setToolTip('LLM Control Center V2')
        menu=W.QMenu(); menu.addAction('Orchestration Workflow',lambda:self.manager.workflow()); menu.addAction('Show widgets',self.manager.show_all); menu.addAction('Quit',self.quit); self.tray.setContextMenu(menu); self.tray_menu=menu
        self.tray.activated.connect(lambda *_:self.manager.show_all()); self.tray.show()
        self.timer=C.QTimer(self); self.timer.timeout.connect(self.refresh); self.timer.start(1000)
        if not offline: self.backend.start()
        self.state.event('cloud',dict(type='desktop_capabilities',platform=app.platformName(),screens=[dict(name=s.name(),width=s.availableGeometry().width(),height=s.availableGeometry().height(),scale=s.devicePixelRatio()) for s in app.screens()],tray=W.QSystemTrayIcon.isSystemTrayAvailable(),positioning='Compositor managed' if self.manager.wayland else 'Restored window position',pin='Compositor dependent'))
    def refresh(self):
        visible=[v for v in list(self.views.values())+[v for _,v in self.extras] if v.isVisible()]
        if not visible: return
        # Check base views for ActivityView/GraphView type
        base_visible = list(self._base_views.values()) + [v for _,v in self.extras]
        snapshot=self.state.snapshot(
            include_events=any(isinstance(v,(ConsoleView,ServiceView)) for v in visible),
            include_samples=any(isinstance(v,(ActivityView, GraphView)) for v in base_visible)
        )
        for view in visible: view.refresh(snapshot)
    def operation(self,key,action,model=None):
        confirmed=False
        if action in ('stop','restart','unload','load'):
            ep=self.state.snapshot()['endpoints'][key]
            if ep.get('active') is True:
                W.QMessageBox.information(None,'Active inference protected','Wait for the current inference to finish before changing service or model state.'); return
            if ep.get('active') is None:
                confirmed=W.QMessageBox.question(None,'Activity unavailable','Cannot verify whether other clients are generating. Continue with this operation, potentially cancelling their requests?',W.QMessageBox.Yes|W.QMessageBox.No,W.QMessageBox.No)==W.QMessageBox.Yes
                if not confirmed: return
        if not self.backend.submit(key,action,model,confirmed): W.QMessageBox.information(None,'Operation in progress','Wait for the current endpoint operation to finish.')
    def extra_console(self,key):
        self.views['Workflow Console'].selector.setCurrentIndex(self.views['Workflow Console'].selector.findData(key)); self.manager.groups[0].select(2)
    def export_history(self,path):
        # Export on a worker so full session I/O never freezes presentation.
        def export():
            try:
                source=self.data_dir/'history.sqlite3'
                with sqlite3.connect(f'file:{source}?mode=ro',uri=True) as db,open(path,'w',newline='') as stream:
                    writer=csv.writer(stream); writer.writerow(['kind','endpoint','timestamp','data'])
                    for record in db.execute('SELECT kind,endpoint,ts,data FROM records WHERE ts>=? ORDER BY ts',(self.backend.started,)): writer.writerow(record)
                self.state.event('cloud',dict(type='history_export',status='complete',path=path))
            except Exception as exc: self.state.event('cloud',dict(type='export_error',error=str(exc)))
        self.backend.pool.submit(export)
    def quit(self):
        with self.state.lock: active=any(self.state.active.values())
        with self.backend.op_lock: busy=any(not f.done() for f in self.backend.operations.values())
        flow=self.views.get('Orchestration Workflow')
        if active or busy or (flow and flow.busy()):
            W.QMessageBox.information(None,'Operations active','The application is monitoring an active request or operation. Hide the widgets or wait for completion before quitting.'); return
        self.shutdown()
    def shutdown(self):
        if self.stopping: return
        self.stopping=True; self.views['Orchestration Workflow'].engine.tick.stop(); self.timer.stop(); self.manager.timer.stop(); self.manager.save(); self.tray.hide()
        for group in self.manager.groups: group.hide()
        # Keep shutdown joins off the GUI thread.
        thread=threading.Thread(target=self.backend.close,daemon=True); thread.start()
        self.exit_timer=C.QTimer(self); self.exit_timer.timeout.connect(lambda:self.app.quit() if not thread.is_alive() else None); self.exit_timer.start(100)


def main():
    parser=argparse.ArgumentParser(description='LLM Control Center V2')
    parser.add_argument('--config',type=Path,default=ROOT/'control-center.json')
    parser.add_argument('--data-dir',type=Path,default=ROOT/'.control-center')
    parser.add_argument('--offline',action='store_true',help='UI validation without network or service operations')
    parser.add_argument('--smoke-seconds',type=int)
    parser.add_argument('--screenshot',type=Path)
    parser.add_argument('--reset-layout',action='store_true',help='Restore the compact default grouping and geometry')
    args=parser.parse_args(); os.umask(0o077)
    config=dict(DEFAULTS)
    if args.config.exists(): config.update(json.loads(args.config.read_text()))
    for field in ('health_interval','graph_interval','idle_health_interval','active_health_interval','idle_graph_interval'):
        if not isinstance(config[field],(int,float)) or config[field]<.25: parser.error(field+' must be >= 0.25')
    weights=config['engagement_weights']
    if len(weights)!=3 or any(not isinstance(x,(int,float)) or x<=0 for x in weights): parser.error('engagement_weights must contain three positive numbers')
    app=W.QApplication(sys.argv); app.setApplicationName('LLM Control Center'); app.setQuitOnLastWindowClosed(False); app.setStyleSheet(STYLE)
    args.data_dir.mkdir(parents=True,exist_ok=True)
    lock=C.QLockFile(str(args.data_dir/'application.lock'))
    socket_name=str(args.data_dir.resolve()/'desktop.sock')
    if not lock.tryLock(0):
        client=N.QLocalSocket(); client.connectToServer(socket_name)
        if client.waitForConnected(1000): client.write(b'show'); client.waitForBytesWritten(1000); client.disconnectFromServer(); return 0
        print('Control Center already running; desktop IPC unavailable.',file=sys.stderr); return 1
    N.QLocalServer.removeServer(socket_name)
    server=N.QLocalServer(); server.setSocketOptions(N.QLocalServer.UserAccessOption); server.listen(socket_name)
    controller=Controller(app,config,args.data_dir,args.offline)
    if args.reset_layout: controller.manager.restore_default()
    def show_existing():
        client=server.nextPendingConnection()
        controller.manager.show_all()
        if client: client.disconnectFromServer(); client.deleteLater()
    server.newConnection.connect(show_existing)
    if args.screenshot: C.QTimer.singleShot(2500,lambda:controller.manager.groups[0].grab().save(str(args.screenshot)))
    if args.smoke_seconds: C.QTimer.singleShot(args.smoke_seconds*1000,controller.shutdown)
    result=app.exec(); lock.unlock(); return result

if __name__=='__main__': raise SystemExit(main())
