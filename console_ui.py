"""Appearance, preferences and managed local inference process for Agent Airlock."""
import json
import os
from pathlib import Path
import queue
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox

from inference_proxy import BIND, PORT, CLIENT, MODEL, UPSTREAM, UPSTREAM_PORT

SETTINGS = Path.home() / "QwenExchange" / "console_settings.json"
DEFAULTS = {"theme": "dark", "proxy_autostart": True}
PALETTES = {
    "dark": dict(bg="#22252a", panel="#2b2f36", field="#1b1e23", fg="#e1e5eb",
                 muted="#9ba5b3", border="#444a54", selection="#345477",
                 green="#78d8a1", blue="#86baff", orange="#ffb16c"),
    "light": dict(bg="#f1f3f6", panel="#e6eaf0", field="#ffffff", fg="#202630",
                  muted="#616a76", border="#c6ced8", selection="#c5dcf7",
                  green="#14783b", blue="#1859a5", orange="#a34a08"),
}

def load_settings():
    result=DEFAULTS.copy()
    try:
        raw=json.loads(SETTINGS.read_text(encoding="utf-8"))
        if raw.get("theme") in PALETTES:result["theme"]=raw["theme"]
        if isinstance(raw.get("proxy_autostart"),bool):result["proxy_autostart"]=raw["proxy_autostart"]
        if isinstance(raw.get("documentation"),dict):result["documentation"]=raw["documentation"]
    except (OSError,ValueError,AttributeError):
        pass
    return result

def save_settings(settings):
    SETTINGS.parent.mkdir(parents=True,exist_ok=True)
    tmp=SETTINGS.with_suffix(".tmp")
    tmp.write_text(json.dumps(settings,indent=2),encoding="utf-8")
    os.replace(tmp,SETTINGS)

def apply_theme(win, theme):
    p=PALETTES[theme]
    style=ttk.Style(win)
    style.theme_use("clam")
    win.configure(bg=p["bg"])
    style.configure(".",background=p["bg"],foreground=p["fg"],
                    fieldbackground=p["field"],bordercolor=p["border"],
                    lightcolor=p["border"],darkcolor=p["border"],troughcolor=p["field"],
                    selectbackground=p["selection"],selectforeground=p["fg"])
    style.configure("TFrame",background=p["bg"])
    style.configure("TLabel",background=p["bg"],foreground=p["fg"])
    style.configure("Muted.TLabel",foreground=p["muted"])
    style.configure("Status.TLabel",font=("Segoe UI",10,"bold"),foreground=p["fg"])
    style.configure("Metric.TLabel",font=("Segoe UI",21,"bold"), foreground=p["fg"])
    style.configure("TButton",background=p["panel"],padding=(9,5))
    style.map("TButton",background=[("active",p["selection"])],foreground=[("disabled",p["muted"])])
    style.configure("TCheckbutton",background=p["bg"],indicatorbackground=p["field"],
                    indicatorforeground=p["fg"])
    style.map("TCheckbutton",background=[("active",p["bg"])],
              indicatorbackground=[("selected",p["selection"])],foreground=[("disabled",p["muted"])])
    style.configure("TCombobox",fieldbackground=p["field"],background=p["panel"],arrowcolor=p["fg"])
    style.map("TCombobox",fieldbackground=[("readonly",p["field"])],foreground=[("readonly",p["fg"])])
    style.configure("TNotebook",background=p["bg"],borderwidth=0)
    style.configure("TNotebook.Tab",background=p["panel"],padding=(15,8))
    style.map("TNotebook.Tab",background=[("selected",p["selection"]),("active",p["selection"])])
    style.configure("Treeview",background=p["field"],fieldbackground=p["field"],
                    foreground=p["fg"],rowheight=25,bordercolor=p["border"])
    style.configure("Treeview.Heading",background=p["panel"],foreground=p["fg"],padding=(5,6))
    style.map("Treeview",background=[("selected",p["selection"])],foreground=[("selected",p["fg"])])
    style.map("Treeview.Heading",background=[("active",p["selection"])])
    style.configure("TScrollbar",background=p["panel"],arrowcolor=p["fg"])
    style.configure("Horizontal.TProgressbar",background=p["blue"],troughcolor=p["field"])
    win.option_add("*TCombobox*Listbox.background",p["field"])
    win.option_add("*TCombobox*Listbox.foreground",p["fg"])
    win.option_add("*TCombobox*Listbox.selectBackground",p["selection"])
    return p

class ProxyProcess:
    """Own only the child we spawned; stdout is a private metrics channel."""
    def __init__(self,script_name="inference_proxy.py"):
        self.proc=None
        self.events=queue.Queue(maxsize=1024)
        self.generation=0
        self.script_name=script_name

    def start(self,extra=()):
        if self.proc is not None and self.proc.poll() is None:return False
        self.stop()
        self.generation+=1
        gen=self.generation
        script=Path(__file__).with_name(self.script_name).resolve()
        self.proc=subprocess.Popen(
            [sys.executable,"-u",str(script),"--managed",*extra],
            stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        proc=self.proc
        def reader():
            try:
                for raw in proc.stdout:
                    try:
                        event=json.loads(raw)
                        if isinstance(event,dict):
                            self.events.put((gen,event),timeout=1)
                    except (ValueError,queue.Full):
                        pass
            finally:
                proc.stdout.close()
        threading.Thread(target=reader,daemon=True).start()
        return True

    def stop(self):
        p=self.proc
        self.proc=None
        self.generation+=1
        if p is None:return
        if p.stdin:
            try:p.stdin.close()
            except OSError:pass
        try:
            p.wait(timeout=0.6)
        except subprocess.TimeoutExpired:
            p.terminate()
            try:p.wait(timeout=0.6)
            except subprocess.TimeoutExpired:
                p.kill();p.wait(timeout=1)

class ProxyPanel:
    def __init__(self, win, frame, status, settings, save):
        self.win=win
        self.frame=frame
        self.status=status
        self.settings=settings
        self.save=save
        self.process=ProxyProcess()
        self.state="Stopped"
        self.started=None
        self.completed=0
        self.failed=0
        self.rates=[]
        self.closed=False
        self.metrics={key:tk.StringVar(value="—") for key in ("activity","elapsed","ttft","rate","tokens","completed","failed","average","ollama")}
        self.autostart=tk.BooleanVar(value=settings["proxy_autostart"])
        self.probe=queue.Queue(maxsize=1)
        self.next_probe=0
        self.probing=False
        self.exit_seen=False
        top=ttk.Frame(frame,padding=(15,12));top.pack(fill="x")
        ttk.Label(top,text="Inference gateway",font=("Segoe UI",16,"bold")).pack(side="left")
        ttk.Button(top,text="Start",command=self.start).pack(side="right",padx=3)
        ttk.Button(top,text="Stop",command=self.stop).pack(side="right",padx=3)
        ttk.Button(top,text="Restart",command=self.restart).pack(side="right",padx=3)
        details=ttk.Frame(frame,padding=(15,3));details.pack(fill="x")
        ttk.Label(details,text=f"{MODEL}  ·  {BIND}:{PORT}  ·  Allowed VM: {CLIENT}",
                  style="Muted.TLabel").pack(side="left")
        ttk.Checkbutton(details,text="Start proxy with console",variable=self.autostart,
                        command=self.set_autostart).pack(side="right")
        metrics=ttk.Frame(frame,padding=(15,10));metrics.pack(fill="x")
        for idx,(key,title) in enumerate((
            ("activity","Current activity"),("elapsed","Request elapsed"),("ttft","Time to first token"),
            ("rate","Last generation (tok/s, approx.)"),("tokens","Last completion tokens"),
            ("completed","Completed requests"),("failed","Failed / rejected requests"),
            ("average","Mean generation (tok/s, approx.)"),("ollama","Local Ollama port"))):
            box=ttk.Frame(metrics,padding=(0,8));box.grid(row=idx//3,column=idx%3,sticky="nsew",padx=(0,15))
            ttk.Label(box,text=title,style="Muted.TLabel").pack(anchor="w")
            ttk.Label(box,textvariable=self.metrics[key],style="Metric.TLabel").pack(anchor="w")
        for i in range(3):metrics.columnconfigure(i,weight=1)
        self.progress=ttk.Progressbar(frame,mode="indeterminate")
        self.progress.pack(fill="x",padx=15,pady=(0,10))
        logframe=ttk.Frame(frame,padding=(15,0,15,12));logframe.pack(fill="both",expand=True)
        ttk.Label(logframe,text="Recent activity",font=("Segoe UI",11,"bold")).pack(anchor="w",pady=(0,5))
        table=ttk.Frame(logframe);table.pack(fill="both",expand=True)
        self.log=ttk.Treeview(table,columns=("time","event","duration"),show="headings",height=7)
        for key,title,width,anchor in (("time","Time",100,"w"),("event","Event",450,"w"),("duration","Duration",120,"e")):
            self.log.heading(key,text=title,anchor=anchor)
            self.log.column(key,width=width,anchor=anchor,stretch=key=="event")
        sc=ttk.Scrollbar(table,orient="vertical",command=self.log.yview)
        self.log.configure(yscrollcommand=sc.set)
        self.log.pack(side="left",fill="both",expand=True);sc.pack(side="right",fill="y")
        self.metrics["completed"].set("0");self.metrics["failed"].set("0")
        self.set_state("Stopped")
        self.win.after(150,self.poll)
        if self.autostart.get():self.win.after(100,self.start)

    def set_autostart(self):
        self.settings["proxy_autostart"]=self.autostart.get()
        self.save()

    def add_log(self,event,seconds=None):
        self.log.insert("",0,values=(time.strftime("%H:%M:%S"),event,
                                     f"{seconds:.2f} s" if isinstance(seconds,(int,float)) else ""))
        children=self.log.get_children()
        if len(children)>200:self.log.delete(*children[200:])

    def set_state(self,state):
        self.state=state
        self.status.set("Proxy: "+state)
        self.metrics["activity"].set(state)
        if state in ("Waiting for response","Generating"):
            self.progress.start(30)
        else:
            self.progress.stop()

    def start(self):
        if self.closed:return
        try:
            if self.process.start():
                self.started=None;self.exit_seen=False
                self.set_state("Starting")
                self.add_log("Starting restricted proxy")
        except OSError:
            self.set_state("Start failed")
            self.add_log("Could not start bundled proxy process")
            messagebox.showerror("Proxy","Could not start the bundled proxy. Check that the files are installed together.")

    def stop(self, confirm=True):
        if confirm and self.started is not None:
            if not messagebox.askyesno("Stop proxy","A request is in progress. Interrupt it?"):return False
        self.process.stop()
        self.started=None
        self.set_state("Stopped")
        self.add_log("Proxy stopped")
        return True

    def restart(self):
        if self.stop():self.start()

    def close(self):
        self.closed=True
        self.stop(confirm=False)

    def handle(self,e):
        event=e.get("event")
        if event=="ready":
            self.set_state("Idle");self.add_log("Listening on restricted VM interface")
        elif event=="bind_failed":
            self.set_state("Bind failed");self.add_log("Cannot bind: check the host virtual network or stop the old proxy")
        elif event=="discovery":
            self.add_log("Model discovery")
        elif event=="rejected":
            self.failed+=1;self.add_log(f"Request rejected (HTTP {e.get('status')})")
        elif event=="request_started":
            self.started=time.monotonic()
            self.set_state("Waiting for response")
            for key in ("elapsed","ttft"):self.metrics[key].set("—")
            self.add_log("Chat request received")
        elif event=="first_token":
            self.set_state("Generating")
            self.metrics["ttft"].set(f"{e['seconds']:.2f} s")
        elif event=="request_finished":
            self.started=None
            self.set_state("Idle")
            self.metrics["elapsed"].set(f"{e['seconds']:.2f} s")
            self.metrics["ttft"].set(f"{e['first_token']:.2f} s" if "first_token" in e else "—")
            self.metrics["rate"].set(f"{e['tokens_per_second']:.1f}" if "tokens_per_second" in e else "—")
            self.metrics["tokens"].set(str(e.get("completion_tokens","—")))
            if e.get("ok"):
                self.completed+=1
                if "tokens_per_second" in e:
                    self.rates.append(e["tokens_per_second"])
                    self.rates=self.rates[-1000:]
                    self.metrics["average"].set(f"{sum(self.rates)/len(self.rates):.1f}")
                self.add_log("Chat completed",e.get("seconds"))
            else:
                self.failed+=1;self.add_log(f"Chat failed or interrupted (HTTP {e.get('status')})",e.get("seconds"))
        self.metrics["completed"].set(str(self.completed));self.metrics["failed"].set(str(self.failed))

    def poll(self):
        if self.closed:return
        while True:
            try:gen,event=self.process.events.get_nowait()
            except queue.Empty:break
            if gen==self.process.generation:self.handle(event)
        p=self.process.proc
        if p is not None and p.poll() is not None and not self.exit_seen:
            self.exit_seen=True
            self.started=None
            if self.state!="Bind failed":
                self.set_state("Exited");self.add_log("Proxy exited; check address or port")
        now=time.monotonic()
        if self.started is not None:self.metrics["elapsed"].set(f"{now-self.started:.1f} s")
        if now>=self.next_probe and not self.probing:
            self.probing=True
            self.next_probe=now+5
            def check():
                try:
                    with socket.create_connection((UPSTREAM,UPSTREAM_PORT),timeout=0.6):pass
                    value="Reachable"
                except OSError:value="Unavailable"
                self.probe.put(value)
            threading.Thread(target=check,daemon=True).start()
        try:value=self.probe.get_nowait()
        except queue.Empty:pass
        else:self.metrics["ollama"].set(value);self.probing=False
        self.win.after(150,self.poll)
