"""生成一份合成游戏目录，用于验证抽词 → 翻译 → 回写全过程是否正常。

不含任何真实游戏资源，纯粹是为了在没有目标游戏时也能跑通回归。
"""
from __future__ import annotations

import json
from pathlib import Path

ITEMS = [
    {"id": 1, "name": "Iron Sword", "iconIndex": 96,
     "description": "A sturdy blade. Deals {0} damage.", "note": "BGM_BATTLE_01"},
    {"id": 2, "name": "Fire Scroll", "iconIndex": 97,
     "description": "<color=#ff0000>Burns</color> all enemies for {0} damage over %s turns."},
    {"id": 3, "name": "Potion", "iconIndex": 98,
     "description": "Restores 50 HP.\nCannot be used in battle."},
]

SYSTEM = {
    "gameTitle": "Ashen Vale",
    "terms": {"basic": ["Level", "HP", "MP", "Attack", "Defense"],
              "commands": ["Fight", "Cast", "Item", "Flee"]},
    "menu": {"newGame": "New Game", "continue": "Continue",
             "options": "Options", "cast": "Cast"},
}

CSV = """key,en,comment
menu.start,Start Game,主菜单
menu.load,Load Game,主菜单
menu.quit,Quit,主菜单
hud.gold,"Gold: {0}",金币显示
npc.guard_01,"Halt! State your business.",卫兵
npc.guard_02,"You may pass, {playerName}.",卫兵
"""

DIALOGUE = """The gate is sealed.
Only the elder may open it.
I have waited a thousand years for this.
Cast
OK
"""

PO_SAMPLE = '''msgid ""
msgstr ""
"Content-Type: text/plain; charset=UTF-8\\n"

msgctxt "menu"
msgid "New Game"
msgstr ""

msgid "Gold: {0}"
msgstr ""
'''

XML_SAMPLE = '''<resources>
  <string name="app_name">Ashen Vale</string>
  <string name="start">Start Game</string>
</resources>
'''

YAML_SAMPLE = '''menu:
  start: "Start Game"
  quit: Quit Game
  gold: "Gold: {0}"
'''

INI_SAMPLE = '''[Menu]
Start=Start Game
Quit = Quit Game
Gold=Gold: {0}
'''

LUA_SAMPLE = '''local L = {
  start = "Start Game",
  ["quit"] = "Quit Game",
  gold = "Gold: {0}",
}
'''

STRINGS_SAMPLE = '''"Start Game" = "Start Game";
"Gold" = "Gold: %@";
'''


def seed(target: str | Path) -> Path:
    root = Path(target)
    (root / "data").mkdir(parents=True, exist_ok=True)
    (root / "loc").mkdir(parents=True, exist_ok=True)
    (root / "data" / "items.json").write_text(
        json.dumps(ITEMS, ensure_ascii=False, indent=2), encoding="utf-8")
    (root / "data" / "System.json").write_text(
        json.dumps(SYSTEM, ensure_ascii=False, indent=2), encoding="utf-8")
    (root / "loc" / "strings.csv").write_text(CSV, encoding="utf-8")
    (root / "loc" / "dialogue.txt").write_text(DIALOGUE, encoding="utf-8")
    # 新增格式样本：gettext / XML / YAML / INI / Lua / Apple .strings
    (root / "loc" / "messages.po").write_text(PO_SAMPLE, encoding="utf-8")
    (root / "loc" / "strings.xml").write_text(XML_SAMPLE, encoding="utf-8")
    (root / "loc" / "ui.yaml").write_text(YAML_SAMPLE, encoding="utf-8")
    (root / "loc" / "config.ini").write_text(INI_SAMPLE, encoding="utf-8")
    (root / "loc" / "lang.lua").write_text(LUA_SAMPLE, encoding="utf-8")
    (root / "loc" / "Localizable.strings").write_text(STRINGS_SAMPLE, encoding="utf-8")
    # 二进制格式样本：RPG Maker Marshal 地图 + Unreal locres
    from .adapters.locres import serialize
    from .adapters.marshal_rb import dumps
    from .selftest import _fake_locres, _fake_map
    (root / "data" / "Map001.rvdata2").write_bytes(dumps(_fake_map()))
    (root / "loc" / "Game.locres").write_bytes(serialize(_fake_locres(2)))
    return root


if __name__ == "__main__":
    print(seed("demo_game"))