"""Expandable logical rows for Tk 8.6, which has a fixed Treeview row height."""
from tkinter import font, ttk


class ExpandableTree(ttk.Treeview):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._original = {}
        self._expanded = {}
        self._owner = {}
        self.row_action = None
        self.action_label = "跳转"
        self._resize = None
        self.bind("<ButtonPress-1>", self._start_resize)
        self.bind("<B1-Motion>", self._resize_column)
        self.bind("<ButtonRelease-1>", self._end_resize)
        self.bind("<Double-1>", self._toggle_row)

    def _start_resize(self, event):
        if self.identify_region(event.x, event.y) == "separator":
            column = self.identify_column(event.x)
            self._resize = column, event.x_root, self.column(column, "width")
            return "break"

    def _resize_column(self, event):
        if self._resize:
            column, start, width = self._resize
            size = max(self.column(column, "minwidth"), width + event.x_root - start)
            self.column(column, width=size, stretch=False)
            return "break"

    def _end_resize(self, event):
        if self._resize:
            self._resize_column(event)
            self._resize = None
            return "break"

    def add_row_action(self, menu, event):
        if self.row_action and self.identify_region(event.x, event.y) in ("cell", "tree"):
            iid = self.identify_row(event.y)
            if iid:
                def invoke():
                    self.selection_set(iid)
                    self.focus(iid)
                    self.row_action()
                menu.add_command(label=self.action_label, command=invoke)

    def _display(self, values):
        return tuple(str(value).replace("\r", " ").replace("\n", " ") for value in values)

    def insert(self, parent, index, iid=None, **kw):
        values = kw.get("values", ())
        multiline = any("\n" in str(v) or "\r" in str(v) for v in values)
        if multiline:
            kw["values"] = self._display(values)
        iid = super().insert(parent, index, iid=iid, **kw)
        if multiline:
            self._original[iid] = tuple(values)
        return iid

    def item(self, item, option=None, **kw):
        if "values" in kw:
            self._collapse(item)
            values = tuple(kw["values"])
            self._original[item] = values
            kw["values"] = self._display(values)
        if option == "values" and item in self._original:
            return self._original[item]
        return super().item(item, option, **kw)

    def set(self, item, column=None, value=None):
        if value is None and column in self["columns"] and item in self._original:
            return self._original[item][self["columns"].index(column)]
        return super().set(item, column, value)

    def delete(self, *items):
        # Treeview deletes descendants too, including detached rows on explicit delete.
        super().delete(*items)
        for mapping in (self._original, self._expanded, self._owner):
            for iid in tuple(mapping):
                if not self.exists(iid):
                    del mapping[iid]

    def identify_row(self, y):
        iid = super().identify_row(y)
        return self._owner.get(iid, iid)

    def get_children(self, item=None):
        children = super().get_children(item)
        return tuple(i for i in children if i not in self._owner) if self._owner else children

    def selection(self):
        return tuple(dict.fromkeys(self._owner.get(i, i) for i in super().selection()))

    def _collapse(self, iid):
        if iid not in self._expanded:
            return
        children, was_open = self._expanded.pop(iid)
        super().delete(*children)
        for child in children:
            self._owner.pop(child, None)
        super().item(iid, values=self._display(self._original[iid]), open=was_open)
        if self._display(self._original[iid]) == self._original[iid]:
            del self._original[iid]

    def _wrap(self, value, width, face):
        lines = []
        for line in str(value).expandtabs(4).split("\n"):
            line = line.rstrip("\r")
            if not line:
                lines.append("")
                continue
            start = 0
            while start < len(line):
                remaining = len(line) - start
                lo, hi = 1, min(remaining, 32)
                while hi < remaining and face.measure(line[start:start + hi]) <= width:
                    hi = min(remaining, hi * 2)
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    if face.measure(line[start:start + mid]) <= width:
                        lo = mid
                    else:
                        hi = mid - 1
                lines.append(line[start:start + lo])
                start += lo
        return lines

    def _toggle_row(self, event):
        if self.identify_region(event.x, event.y) not in ("cell", "tree"):
            return
        iid = self.identify_row(event.y)
        if not iid:
            return
        self.selection_set(iid)
        self.focus(iid)
        if iid in self._expanded:
            self._collapse(iid)
            return "break"
        values = tuple(map(str, self.item(iid, "values")))
        face = font.Font(root=self, font=ttk.Style(self).lookup("Treeview", "font") or "TkDefaultFont")
        visible = self["displaycolumns"]
        lines = [self._wrap(v, max(1, self.column(c, "width") - 10), face)
                 if "#all" in visible or c in visible else [v]
                 for c, v in zip(self["columns"], values)]
        height = max(map(len, lines), default=1)
        self._original[iid] = values
        was_open = super().item(iid, "open")
        children = []
        for index in range(height):
            cells = tuple(parts[index] if index < len(parts) else "" for parts in lines)
            if not index:
                super().item(iid, values=cells, open=True)
            else:
                child = super().insert(iid, index - 1, values=cells, tags=self.item(iid, "tags"))
                self._owner[child] = iid
                children.append(child)
        self._expanded[iid] = children, was_open
        return "break"
