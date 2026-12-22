"""A small desktop launcher for pyvm, styled after Claude.

`python3 -m pyvm --gui` opens this window instead of the text menu.  It does the
same job the boot menu does -- choose a kernel, a root filesystem and some
options, or reopen a saved VM -- and it also lists the machines you have *frozen*
(pyvm/snapshot.py) so you can thaw one with a click.  Picking something closes
the window and hands an ordinary argument list back to the command line, so the
Linux console then runs in the terminal you launched from, exactly as always.

The heavy lifting is shared with the text launcher: a hidden `launcher.Menu`
holds the real settings and turns them into the command line, so the two front
ends can never drift apart.  This file is only the window.

It needs Tk (python3-tk) and a display; `available()` says whether both are
there, and `choose()` falls back to the text menu when they are not.
"""

import os

from . import launcher
from . import snapshot

# ------------------------------------------------------------------ the look
# A warm, paper-like palette in the spirit of Claude: cream ground, clay accent.
INK = '#2B2B28'
MUTED = '#73726C'
CREAM = '#F0EEE6'
CARD = '#FAF9F5'
LINE = '#E3E0D6'
CLAY = '#D97757'          # the primary accent
CLAY_DK = '#C25D3C'       # pressed / hover
WHITE = '#FFFFFF'


def _font(size, weight='normal'):
    # DejaVu Sans is the usual Linux default and reads cleanly at these sizes.
    for family in ('Styrene B', 'Helvetica Neue', 'DejaVu Sans', 'Helvetica'):
        return (family, size, weight)


def available():
    """True when a Tk window can actually be opened here."""
    if not (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')):
        return False
    try:
        import tkinter
        root = tkinter.Tk()
        root.destroy()
        return True
    except Exception:
        return False


# ------------------------------------------------------------------ widgets
def _round_rect(canvas, x1, y1, x2, y2, r, **kw):
    r = min(r, (x2 - x1) // 2, (y2 - y1) // 2)
    pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
           x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
    return canvas.create_polygon(pts, smooth=True, **kw)


class RoundButton:
    """A flat, rounded button drawn on a canvas, with a hover state."""

    def __init__(self, parent, text, command, primary=True, width=140, height=38):
        import tkinter as tk
        bg = parent.cget('bg')
        self.c = tk.Canvas(parent, width=width, height=height, bg=bg,
                           highlightthickness=0, cursor='hand2')
        self.primary = primary
        self.fill = CLAY if primary else CARD
        self.hover = CLAY_DK if primary else WHITE
        self.fg = WHITE if primary else INK
        self.command = command
        self._shape = _round_rect(self.c, 1, 1, width - 1, height - 1, 10,
                                  fill=self.fill, outline='' if primary else LINE)
        self._label = self.c.create_text(width // 2, height // 2, text=text,
                                         fill=self.fg, font=_font(11, 'bold'))
        self.c.bind('<Enter>', lambda e: self.c.itemconfig(self._shape, fill=self.hover))
        self.c.bind('<Leave>', lambda e: self.c.itemconfig(self._shape, fill=self.fill))
        self.c.bind('<Button-1>', lambda e: self.command())

    def grid(self, **kw):
        self.c.grid(**kw)
        return self

    def pack(self, **kw):
        self.c.pack(**kw)
        return self


class App:
    def __init__(self, root='.'):
        import tkinter as tk
        from tkinter import ttk

        self.root = root
        self.menu = launcher.Menu(root)       # the real settings live here
        self.result = None
        self._vars = []                       # live references to combobox variables

        self.win = tk.Tk()
        self.win.title('pyvm')
        self.win.configure(bg=CREAM)
        self.win.geometry('960x660')
        self.win.minsize(820, 560)

        style = ttk.Style(self.win)
        try:
            style.theme_use('clam')
        except tk.TclError:
            pass
        style.configure('TCombobox', fieldbackground=WHITE, background=WHITE,
                        bordercolor=LINE, arrowcolor=INK, foreground=INK,
                        lightcolor=LINE, darkcolor=LINE, borderwidth=1, padding=6)
        # Readonly comboboxes otherwise draw their text as a grey "selection"
        # that vanishes on the light field; pin the colours in every state.
        style.map('TCombobox',
                  fieldbackground=[('readonly', WHITE), ('focus', WHITE)],
                  foreground=[('readonly', INK), ('focus', INK)],
                  selectbackground=[('readonly', WHITE), ('focus', WHITE)],
                  selectforeground=[('readonly', INK), ('focus', INK)],
                  arrowcolor=[('active', CLAY)])
        self.win.option_add('*TCombobox*Listbox.background', WHITE)
        self.win.option_add('*TCombobox*Listbox.foreground', INK)
        self.win.option_add('*TCombobox*Listbox.selectBackground', CLAY)
        self.win.option_add('*TCombobox*Listbox.selectForeground', WHITE)

        self._build_header()
        body = tk.Frame(self.win, bg=CREAM)
        body.pack(fill='both', expand=True, padx=22, pady=(4, 20))
        body.columnconfigure(0, weight=3, uniform='col')
        body.columnconfigure(1, weight=4, uniform='col')
        body.rowconfigure(0, weight=1)
        self._build_start(body)
        self._build_resume(body)

    # ---------------------------------------------------------- header
    def _build_header(self):
        import tkinter as tk
        bar = tk.Frame(self.win, bg=CREAM)
        bar.pack(fill='x', padx=24, pady=(20, 8))
        tk.Label(bar, text='\u273b', bg=CREAM, fg=CLAY,
                 font=_font(22, 'bold')).pack(side='left')
        box = tk.Frame(bar, bg=CREAM)
        box.pack(side='left', padx=10)
        tk.Label(box, text='pyvm', bg=CREAM, fg=INK,
                 font=_font(20, 'bold')).pack(anchor='w')
        tk.Label(box, text='a RISC-V machine in Python  \u00b7  start one, or thaw a frozen one',
                 bg=CREAM, fg=MUTED, font=_font(10)).pack(anchor='w')

    # ---------------------------------------------------------- left: start
    def _card(self, parent, title):
        import tkinter as tk
        outer = tk.Frame(parent, bg=LINE)
        inner = tk.Frame(outer, bg=CARD)
        inner.pack(fill='both', expand=True, padx=1, pady=1)
        head = tk.Label(inner, text=title, bg=CARD, fg=MUTED,
                        font=_font(10, 'bold'))
        head.pack(anchor='w', padx=18, pady=(16, 8))
        return outer, inner

    def _combo(self, parent, label, field, on_change=None):
        import tkinter as tk
        from tkinter import ttk
        tk.Label(parent, text=label, bg=CARD, fg=INK,
                 font=_font(10, 'bold')).pack(anchor='w', padx=18, pady=(8, 2))
        values = [self._opt_text(field, i) for i in range(len(field.options))] or ['(none)']
        var = tk.StringVar(value=values[field.index] if field.options else '(none)')
        self._vars.append(var)                 # keep a reference: a GC'd StringVar blanks the box
        cb = ttk.Combobox(parent, textvariable=var, values=values, state='readonly')
        cb.pack(fill='x', padx=18)

        def changed(_e=None):
            if field.options:
                field.index = cb.current()
            if on_change:
                on_change()
        cb.bind('<<ComboboxSelected>>', changed)
        return cb, var

    @staticmethod
    def _opt_text(field, i):
        value, detail = field.options[i]
        show = field.fmt(value) if getattr(field, 'fmt', None) else None
        if show is None:
            if isinstance(value, tuple):
                value = value[0]
            show = os.path.basename(value) if isinstance(value, str) and os.sep in value \
                else ('(none)' if value is None else str(value))
        return '%s  --  %s' % (show, detail) if detail else show

    def _build_start(self, body):
        import tkinter as tk
        outer, card = self._card(body, 'START A MACHINE')
        outer.grid(row=0, column=0, sticky='nsew', padx=(0, 11))

        by = self.menu.by_key
        self.cb_kernel, _ = self._combo(card, 'Kernel', by['kernel'])
        self.cb_root, _ = self._combo(card, 'Root filesystem', by['root'])
        self.cb_mem, _ = self._combo(card, 'Memory', by['mem'])
        self.cb_net, _ = self._combo(card, 'Network', by['net'])

        self.cb_vm, self.var_vm = self._combo(card, 'Saved VM', self.menu.vm_field,
                                              on_change=self._load_vm)

        btns = tk.Frame(card, bg=CARD)
        btns.pack(fill='x', padx=18, pady=18)
        RoundButton(btns, 'Boot', self._boot, primary=True).pack(side='left')
        RoundButton(btns, 'Save as VM...', self._save_vm, primary=False,
                    width=120).pack(side='left', padx=8)

        self.msg = tk.Label(card, text='', bg=CARD, fg=CLAY_DK, font=_font(9))
        self.msg.pack(anchor='w', padx=18, pady=(0, 10))

    # ---------------------------------------------------------- right: resume
    def _build_resume(self, body):
        import tkinter as tk
        outer, card = self._card(body, 'FROZEN MACHINES')
        outer.grid(row=0, column=1, sticky='nsew')

        wrap = tk.Frame(card, bg=CARD)
        wrap.pack(fill='both', expand=True, padx=10, pady=(0, 12))
        self.canvas = tk.Canvas(wrap, bg=CARD, highlightthickness=0)
        sb = tk.Scrollbar(wrap, orient='vertical', command=self.canvas.yview)
        self.snaplist = tk.Frame(self.canvas, bg=CARD)
        self.snaplist.bind('<Configure>',
                           lambda e: self.canvas.configure(scrollregion=self.canvas.bbox('all')))
        self._win = self.canvas.create_window((0, 0), window=self.snaplist, anchor='nw')
        self.canvas.bind('<Configure>', lambda e: self.canvas.itemconfig(self._win, width=e.width))
        self.canvas.configure(yscrollcommand=sb.set)
        self.canvas.pack(side='left', fill='both', expand=True)
        sb.pack(side='right', fill='y')
        self._refresh_snaps()

    def _refresh_snaps(self):
        import tkinter as tk
        for w in self.snaplist.winfo_children():
            w.destroy()
        snaps = snapshot.list_snaps(self.root)
        if not snaps:
            tk.Label(self.snaplist, bg=CARD, fg=MUTED, justify='left', font=_font(10),
                     text='No frozen machines yet.\n\nBoot one, then press Ctrl-A S in the\n'
                          'terminal to freeze it here.').pack(anchor='w', padx=12, pady=16)
            return
        for s in snaps:
            self._snap_card(s)

    def _snap_card(self, s):
        import tkinter as tk
        outer = tk.Frame(self.snaplist, bg=LINE)
        outer.pack(fill='x', padx=8, pady=5)
        row = tk.Frame(outer, bg=WHITE)
        row.pack(fill='x', padx=1, pady=1)
        left = tk.Frame(row, bg=WHITE)
        left.pack(side='left', fill='x', expand=True, padx=14, pady=10)
        tk.Label(left, text=s.get('name', '?'), bg=WHITE, fg=INK, anchor='w',
                 font=_font(12, 'bold')).pack(anchor='w')
        disk = os.path.basename(s.get('disk_src') or '') if s.get('has_disk') else 'no disk'
        sub = '%s  \u00b7  %s MiB  \u00b7  %s' % (s.get('created_str', '?'),
                                                 s.get('mem_mb', '?'), disk or 'disk')
        tk.Label(left, text=sub, bg=WHITE, fg=MUTED, anchor='w',
                 font=_font(9)).pack(anchor='w')
        if s.get('note'):
            tk.Label(left, text=s['note'], bg=WHITE, fg=MUTED, anchor='w',
                     font=_font(9, 'italic')).pack(anchor='w')
        acts = tk.Frame(row, bg=WHITE)
        acts.pack(side='right', padx=12)
        RoundButton(acts, 'Resume', lambda n=s['name']: self._resume(n),
                    primary=True, width=92, height=34).pack(side='top', pady=(8, 3))
        RoundButton(acts, 'Delete', lambda n=s['name']: self._delete(n),
                    primary=False, width=92, height=28).pack(side='top', pady=(0, 8))

    # ---------------------------------------------------------- actions
    def _flash(self, text):
        self.msg.configure(text=text)

    def _load_vm(self):
        name = self.menu.vm_field.value
        if name:
            self.menu.load_vm(name)
            self._sync_combos()
            self._flash('opened saved VM "%s"' % name)

    def _sync_combos(self):
        by = self.menu.by_key
        for cb, f in ((self.cb_kernel, by['kernel']), (self.cb_root, by['root']),
                      (self.cb_mem, by['mem']), (self.cb_net, by['net'])):
            if f.options:
                cb.current(f.index)

    def _boot(self):
        bad = self.menu.problems()
        if bad:
            self._flash(bad[0])
            return
        self.menu.probe.save(self.menu.snapshot(), self.menu.vms)
        self.result = self.menu.argv()
        self.win.destroy()

    def _save_vm(self):
        from tkinter import simpledialog
        name = simpledialog.askstring('Save VM', 'Name this machine:',
                                      parent=self.win, initialvalue=self.menu.current_vm or '')
        if name:
            self._flash(self.menu.save_vm(name))
            self.cb_vm.configure(values=[self._opt_text(self.menu.vm_field, i)
                                         for i in range(len(self.menu.vm_field.options))])
            self.var_vm.set(self._opt_text(self.menu.vm_field, self.menu.vm_field.index))

    def _resume(self, name):
        self.result = ['--resume', name]
        self.win.destroy()

    def _delete(self, name):
        from tkinter import messagebox
        if messagebox.askyesno('Delete snapshot', 'Delete frozen machine "%s"?' % name,
                               parent=self.win):
            snapshot.delete(self.root, name)
            self._refresh_snaps()

    def run(self):
        self.win.mainloop()
        return self.result


def choose(root='.'):
    """Show the window and return an argv list to boot with, or None.

    Falls back to the text menu when Tk or a display is unavailable."""
    try:
        import tkinter                                          # noqa: F401
    except Exception:
        return launcher.text_menu(root)
    try:
        return App(root).run()
    except Exception:
        # A broken display should never stop the VM from starting.
        return launcher.choose(root)
