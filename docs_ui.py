"""Host-only controls and activity monitor for the documentation gateways."""
import json
import queue
import time
import tkinter as tk
from tkinter import ttk,messagebox
from console_ui import ProxyProcess
from airlock_config import validate_documentation as validate_settings

SERVICES = ("learn", "web")

class DocumentationPanel:
    def __init__(self,win,frame,prefs,save,gateways,save_documentation):
        self.win=win
        self.prefs=prefs
        self.save=save
        self.closed=False
        self.network=gateways["network"]
        self.cfg=gateways["documentation"]
        self.save_documentation=save_documentation
        enabled=prefs["documentation_autostart"]
        self.procs={k:ProxyProcess("docs_proxy.py") for k in SERVICES}
        self.enabled={k:tk.BooleanVar(value=enabled[k]) for k in SERVICES}
        self.states={k:tk.StringVar(value="Stopped") for k in SERVICES}
        self.stats={k:{"completed":0,"failed":0,"active":0} for k in SERVICES}
        self.counts={k:tk.StringVar(value="0 completed · 0 failed") for k in SERVICES}
        self.exited={k:False for k in SERVICES}
        self.active={k:set() for k in SERVICES}
        self.hosts=tk.StringVar(value=", ".join(self.cfg["hosts"]))
        self.rate=tk.StringVar(value=str(self.cfg["rate"]))
        self.request=tk.StringVar(value=str(self.cfg["request_kib"]))
        self.response=tk.StringVar(value=str(self.cfg["response_kib"]))
        top=ttk.Frame(frame,padding=(15,10));top.pack(fill="x")
        ttk.Label(top,text="Documentation gateways",font=("Segoe UI",16,"bold")).pack(side="left")
        ttk.Button(top,text="Stop both",command=self.stop_both).pack(side="right")
        services=ttk.Frame(frame,padding=(15,0));services.pack(fill="x")
        for idx,(key,name) in enumerate((("learn","Microsoft Learn MCP"),("web","Whitelisted web documentation"))):
            box=ttk.Frame(services,padding=(0,8,15,8))
            box.grid(row=0,column=idx,sticky="nsew")
            services.columnconfigure(idx,weight=1)
            ttk.Label(box,text=name,font=("Segoe UI",12,"bold")).pack(anchor="w")
            ttk.Label(box,text=f"http://{self.network['host_ip']}:{self.network[key+'_port']}/mcp",style="Muted.TLabel").pack(anchor="w")
            ttk.Checkbutton(box,text="Enabled / start with console",variable=self.enabled[key],
                            command=lambda k=key:self.toggle(k)).pack(anchor="w",pady=3)
            ttk.Label(box,textvariable=self.states[key],style="Status.TLabel").pack(anchor="w")
            ttk.Label(box,textvariable=self.counts[key],style="Muted.TLabel").pack(anchor="w")
            ttk.Button(box,text="Restart",command=lambda k=key:self.restart(k)).pack(anchor="w",pady=(4,0))
        opts=ttk.Frame(frame,padding=(15,8));opts.pack(fill="x")
        ttk.Label(opts,text="Web hostnames (exact, comma-separated)").pack(anchor="w")
        ttk.Entry(opts,textvariable=self.hosts).pack(fill="x",pady=(3,8))
        row=ttk.Frame(opts);row.pack(fill="x")
        for var,label in ((self.rate,"Tool calls/min/service"),(self.request,"Request KiB"),(self.response,"Response KiB")):
            ttk.Label(row,text=label).pack(side="left",padx=(0,4))
            ttk.Entry(row,textvariable=var,width=7).pack(side="left",padx=(0,14))
        ttk.Button(row,text="Apply settings",command=self.apply).pack(side="right")
        ttk.Label(opts,text="Changes restart enabled gateways. Private IPs and arbitrary tunnels are always blocked.",
                  style="Muted.TLabel").pack(anchor="w",pady=(6,0))
        logframe=ttk.Frame(frame,padding=(15,5,15,12));logframe.pack(fill="both",expand=True)
        toolbar=ttk.Frame(logframe);toolbar.pack(fill="x",pady=(0,5))
        ttk.Label(toolbar,text="Documentation activity",font=("Segoe UI",11,"bold")).pack(side="left")
        ttk.Button(toolbar,text="Clear log",command=self.clear_log).pack(side="right")
        table=ttk.Frame(logframe);table.pack(fill="both",expand=True)
        self.log=ttk.Treeview(table,columns=("time","service","event","query","result"),show="headings",height=6)
        for k,title,width,anchor,stretch in (("time","Time",85,"w",False),("service","Service",90,"w",False),
              ("event","Event / tool",240,"w",True),("query","Outgoing query / URL",450,"w",True),("result","Result",150,"e",False)):
            self.log.heading(k,text=title,anchor=anchor)
            self.log.column(k,width=width,anchor=anchor,stretch=stretch)
        scroll=ttk.Scrollbar(table,orient="vertical",command=self.log.yview)
        hscroll=ttk.Scrollbar(table,orient="horizontal",command=self.log.xview)
        self.log.configure(yscrollcommand=scroll.set,xscrollcommand=hscroll.set)
        self.log.grid(row=0,column=0,sticky="nsew");scroll.grid(row=0,column=1,sticky="ns")
        hscroll.grid(row=1,column=0,sticky="ew")
        table.rowconfigure(0,weight=1);table.columnconfigure(0,weight=1)
        self.details=tk.StringVar(value="Select an activity row to inspect the full query. Log is in memory only.")
        ttk.Label(logframe,textvariable=self.details,wraplength=1150).pack(anchor="w",pady=(4,0))
        self.log.bind("<<TreeviewSelect>>",self.select)
        win.after(150,self.poll)
        for key in SERVICES:
            if self.enabled[key].get():win.after(120,lambda k=key:self.start(k))

    def persist(self):
        self.prefs["documentation_autostart"]={k:v.get() for k,v in self.enabled.items()}
        self.save()
    def start(self,k):
        if self.closed or not self.enabled[k].get():return
        try:
            if self.procs[k].start(("--service",k,"--settings",json.dumps(self.cfg),"--network",json.dumps(self.network))):
                self.states[k].set("Starting");self.exited[k]=False
        except OSError:
            self.states[k].set("Start failed")
            self.add(k,"Could not start bundled gateway")
    def stop(self,k):
        self.procs[k].stop()
        self.active[k].clear()
        self.stats[k]["active"]=0
        self.states[k].set("Stopped")
        self.add(k,"Stopped")
    def toggle(self,k):
        self.persist()
        if self.enabled[k].get():self.start(k)
        else:self.stop(k)
    def restart(self,k):
        self.stop(k)
        self.enabled[k].set(True)
        self.persist();self.start(k)
    def stop_both(self):
        for k in SERVICES:
            self.enabled[k].set(False);self.stop(k)
        self.persist()
    def apply(self):
        try:
            cfg=validate_settings({"hosts":[h.strip() for h in self.hosts.get().split(",") if h.strip()],
                                   "rate":int(self.rate.get()),"request_kib":int(self.request.get()),
                                   "response_kib":int(self.response.get())})
        except (ValueError,TypeError) as e:
            messagebox.showerror("Documentation settings",str(e));return
        try:
            self.save_documentation(cfg)
        except (OSError,ValueError) as e:
            messagebox.showerror("Documentation settings",str(e));return
        for k in SERVICES:self.stop(k)
        self.cfg=cfg;self.hosts.set(", ".join(cfg["hosts"]))
        for k in SERVICES:
            if self.enabled[k].get():self.start(k)
    def add(self,k,event,query="",result=""):
        self.log.insert("",0,values=(time.strftime("%H:%M:%S"),k,event,query,result))
        children=self.log.get_children()
        if len(children)>300:self.log.delete(*children[300:])
    def clear_log(self):
        children=self.log.get_children()
        if children:self.log.delete(*children)
        self.details.set("")
    def select(self,event=None):
        items=self.log.selection()
        if items:
            values=self.log.item(items[0],"values")
            self.details.set(values[3] if len(values)>3 and values[3] else values[2])
    def poll(self):
        if self.closed:return
        for k,p in self.procs.items():
            while True:
                try:gen,event=p.events.get_nowait()
                except queue.Empty:break
                if gen!=p.generation:continue
                kind=event.get("event")
                if kind=="ready":
                    self.states[k].set("Listening");self.add(k,"Listening")
                elif kind=="config_failed":
                    self.states[k].set("Config failed");self.add(k,"Gateway configuration rejected")
                elif kind=="bind_failed":
                    self.states[k].set("Bind failed");self.add(k,"Failed to bind; check the host virtual network or port")
                elif kind=="request":
                    self.active[k].add(event.get("rid"))
                    self.add(k,event.get("detail","Request"),event.get("query",""))
                elif kind in ("finished","rejected"):
                    self.active[k].discard(event.get("rid"))
                    status=event.get("status",0)
                    ok=kind=="finished" and 200<=status<300
                    self.stats[k]["completed" if ok else "failed"]+=1
                    result=f"HTTP {status}"
                    if "seconds" in event:result+=f" · {event['seconds']:.1f}s"
                    self.add(k,event.get("detail","Request"),"",result)
            if p.proc is not None and p.proc.poll() is not None and not self.exited[k]:
                self.exited[k]=True
                self.active[k].clear()
                if self.states[k].get() not in ("Bind failed","Config failed"):self.states[k].set("Exited")
            st=self.stats[k]
            self.counts[k].set(f"{st['completed']} completed · {st['failed']} failed · {len(self.active[k])} active")
        self.win.after(150,self.poll)
    def close(self):
        self.closed=True
        for p in self.procs.values():p.stop()
