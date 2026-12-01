"""robots.txt rules the way the standard (RFC 9309) and Google apply them.

Python's urllib.robotparser applies the FIRST rule that matches, so a robots.txt starting with "Allow: /"
would allow everything. Here the MOST SPECIFIC rule wins (longest pattern); on a tie, Allow wins.
Supports "*" wildcards and "$" end anchors, and groups for several user agents.

Shared by the app (app/brandkit.py) and the renderer container (copied in at build time).
"""
import re
from urllib.parse import unquote, urlsplit


class Robots:
    def __init__(self, text="", allow_all=False, disallow_all=False):
        self.allow_all, self.disallow_all = allow_all, disallow_all
        self.groups = []                          # [(set of agent tokens, [(allow: bool, pattern)])]
        agents, rules, last_was_agent = set(), [], False
        for raw in (text or "").splitlines():
            line = raw.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            key, val = (x.strip() for x in line.split(":", 1))
            key = key.lower()
            if key == "user-agent":
                if not last_was_agent and agents:  # a new group starts
                    self.groups.append((agents, rules))
                    agents, rules = set(), []
                agents.add(val.lower())
                last_was_agent = True
            elif key in ("allow", "disallow"):
                last_was_agent = False
                if agents and val:                 # "Disallow:" (empty) allows everything: no rule
                    rules.append((key == "allow", val))
            else:
                last_was_agent = False
        if agents:
            self.groups.append((agents, rules))

    def _rules_for(self, token):
        token = token.lower()
        mine = [r for agents, rules in self.groups for r in rules if any(a != "*" and a in token for a in agents)]
        if mine or any(any(a != "*" and a in token for a in agents) for agents, _ in self.groups):
            return mine
        return [r for agents, rules in self.groups if "*" in agents for r in rules]

    @staticmethod
    def _match(pattern, path):
        rx = "".join(".*" if ch == "*" else ("$" if ch == "$" and i == len(pattern) - 1 else re.escape(ch))
                     for i, ch in enumerate(pattern))
        return re.match(rx, path) is not None

    def can_fetch(self, token, url):
        if self.disallow_all:
            return False
        if self.allow_all:
            return True
        p = urlsplit(url)
        path = unquote(p.path or "/") + (f"?{unquote(p.query)}" if p.query else "")
        if path == "/robots.txt":
            return True
        best = None                               # (length, allow)
        for allow, pat in self._rules_for(token):
            if self._match(unquote(pat), path):
                cand = (len(pat), allow)
                if best is None or cand[0] > best[0] or (cand[0] == best[0] and allow):
                    best = cand
        return True if best is None else best[1]
