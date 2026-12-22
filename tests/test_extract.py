"""Structured page extraction for wikis, guides, and articles."""

from __future__ import annotations

from ai_assistant.web import MAX_TEXT, WebClient, excerpt_text, extract_text

MEDIAWIKI = """
<html>
<head>
  <title>Malenia, Blade of Miquella - Eldenpedia - Fandom</title>
  <meta property="og:title" content="Malenia, Blade of Miquella" />
  <meta name="description" content="Malenia is a demigod boss in Elden Ring." />
</head>
<body>
  <div id="mw-navigation">Wiki navigation chrome</div>
  <a class="mw-jump-link" href="#content">Jump to content</a>
  <div class="fandom-community-header">Fandom community header</div>
  <div id="mw-content-text">
    <div class="mw-parser-output">
      <aside class="portable-infobox" role="complementary">
        <h2 class="pi-title">Malenia</h2>
        <div class="pi-item pi-data">
          <h3 class="pi-data-label">Location</h3>
          <div class="pi-data-value">Elphael, Brace of the Haligtree</div>
        </div>
        <div class="pi-item pi-data">
          <h3 class="pi-data-label">Weakness</h3>
          <div class="pi-data-value">Fire and Bleed</div>
        </div>
      </aside>
      <p>Malenia is an optional boss who waits in the Haligtree.</p>
      <h2>Strategy <span class="mw-editsection">[edit]</span></h2>
      <p>Stay close and punish her Waterfowl Dance after the third flurry.</p>
      <ul>
        <li>Bring fire grease</li>
        <li>Summon a spirit ash</li>
      </ul>
      <table class="wikitable">
        <tr><th>Phase</th><th>Health</th><th>Notes</th></tr>
        <tr><td>1</td><td>18450</td><td>Scarlet Aeonia begins</td></tr>
        <tr><td>2</td><td>18450</td><td>Rot clones appear</td></tr>
      </table>
      <table class="navbox">
        <tr><td>Bosses</td><td>Margit · Godrick · Malenia</td></tr>
      </table>
      <div id="catlinks">Categories: Bosses</div>
    </div>
  </div>
  <div class="license-description">Licensed under CC-BY-SA</div>
</body>
</html>
"""

PCGW = """
<html>
<head><title>Elden Ring - PCGamingWiki</title></head>
<body>
  <div id="mw-content-text">
    <div class="mw-parser-output">
      <h2>Configuration file(s) location</h2>
      <table class="wikitable">
        <tr><th>System</th><th>Location</th></tr>
        <tr><td>Windows</td><td>%APPDATA%\\EldenRing\\</td></tr>
        <tr><td>Steam Play</td><td>&lt;SteamLibrary&gt;/steamapps/compatdata/1245620/pfx/</td></tr>
      </table>
      <h2>Issues fixed</h2>
      <table class="wikitable">
        <tr><th>Issue</th><th>Fix</th></tr>
        <tr><td>Ultrawide HUD</td><td>Use Flawless Widescreen</td></tr>
        <tr><td>Stuttering</td><td>Disable vsync and cap the frame rate</td></tr>
      </table>
      <pre>eldenring.exe -window-mode exclusive</pre>
    </div>
  </div>
</body>
</html>
"""

STEAM_GUIDE = """
<html>
<head>
  <title>Steam Community :: Guide :: Malenia strategy</title>
  <meta property="og:title" content="Malenia strategy" />
</head>
<body>
  <div class="global-navigation">Store Community About</div>
  <div class="guide subSections">
    <div class="subSection">
      <div class="subSectionTitle">Phase 1</div>
      <div class="subSectionDesc">Circle to her right and punish the kick.</div>
    </div>
    <div class="subSection">
      <div class="subSectionTitle">Waterfowl Dance</div>
      <div class="subSectionDesc">Unlock and run on the first flurry, then dodge twice.</div>
    </div>
  </div>
  <div class="page-footer">Valve copyright</div>
</body>
</html>
"""

ARTICLE = """
<html>
<head>
  <title>How to beat Malenia</title>
  <meta name="description" content="A short guide to the Haligtree fight." />
</head>
<body>
  <header>Site banner and login</header>
  <nav>Home Guides News</nav>
  <article>
    <h1>How to beat Malenia</h1>
    <p>The fight is in Elphael after the Haligtree.</p>
    <h2>Loadout</h2>
    <ol>
      <li>High poise armor</li>
      <li>A fast bleed weapon</li>
    </ol>
  </article>
  <aside>Related articles and ads</aside>
  <footer>Copyright 2026 Example Guides</footer>
</body>
</html>
"""


def _long_wiki() -> str:
    filler = "This paragraph is unrelated lore about the Erdtree and distant lands. " * 40
    return f"""
    <html><head><title>Malenia</title></head>
    <body>
      <div id="mw-content-text">
        <div class="mw-parser-output">
          <p>Malenia is a boss in Elden Ring.</p>
          <aside class="portable-infobox">
            <div class="pi-item pi-data">
              <h3 class="pi-data-label">Location</h3>
              <div class="pi-data-value">Elphael</div>
            </div>
          </aside>
          <h2>Lore</h2>
          <p>{filler}</p>
          <h2>Drops</h2>
          <p>{filler}</p>
          <h2>Waterfowl Dance</h2>
          <p>Waterfowl Dance is her most dangerous combo. Dodge the first flurry by running away, then roll twice.</p>
          <h2>Trivia</h2>
          <p>{filler}</p>
        </div>
      </div>
    </body></html>
    """


def test_mediawiki_page_keeps_infobox_table_and_drops_chrome() -> None:
    title, text = extract_text(MEDIAWIKI)
    assert title == "Malenia, Blade of Miquella"
    assert "Malenia is a demigod boss" in text
    assert "Location: Elphael, Brace of the Haligtree" in text
    assert "Weakness: Fire and Bleed" in text
    assert "## Strategy" in text
    assert "[edit]" not in text
    assert "- Bring fire grease" in text
    assert "| Phase | Health | Notes |" in text
    assert "| 1 | 18450 | Scarlet Aeonia begins |" in text
    assert "Wiki navigation chrome" not in text
    assert "Jump to content" not in text
    assert "Fandom community header" not in text
    assert "Margit" not in text
    assert "Categories: Bosses" not in text
    assert "CC-BY-SA" not in text


def test_pcgamingwiki_settings_table_and_launch_options() -> None:
    title, text = extract_text(PCGW)
    assert "PCGamingWiki" not in title
    assert "## Configuration file(s) location" in text
    assert "| System | Location |" in text
    assert "%APPDATA%" in text
    assert "Ultrawide HUD" in text
    assert "Flawless Widescreen" in text
    assert "```" in text
    assert "eldenring.exe -window-mode exclusive" in text


def test_steam_guide_keeps_subsection_headings() -> None:
    title, text = extract_text(STEAM_GUIDE)
    assert title == "Malenia strategy"
    assert "## Phase 1" in text
    assert "Circle to her right" in text
    assert "## Waterfowl Dance" in text
    assert "run on the first flurry" in text
    assert "Store Community About" not in text
    assert "Valve copyright" not in text


def test_generic_article_prefers_article_over_chrome() -> None:
    title, text = extract_text(ARTICLE)
    assert title == "How to beat Malenia"
    assert "A short guide to the Haligtree fight." in text
    assert "The fight is in Elphael" in text
    assert "1. High poise armor" in text
    assert "2. A fast bleed weapon" in text
    assert "Site banner" not in text
    assert "Home Guides News" not in text
    assert "Related articles" not in text
    assert "Copyright 2026" not in text


def test_query_focus_keeps_relevant_section_on_long_page() -> None:
    title, text = extract_text(_long_wiki(), limit=900, query="How do I dodge Waterfowl Dance?")
    assert title == "Malenia"
    assert "Malenia is a boss" in text
    assert "Location: Elphael" in text
    assert "Waterfowl Dance is her most dangerous combo" in text
    assert "Truncated" in text
    lore_only, lore_text = extract_text(_long_wiki(), limit=900)
    assert "Malenia is a boss" in lore_text
    assert len(text) <= 900
    assert len(lore_text) <= 900
    assert lore_only == "Malenia"


def test_excerpt_without_query_cuts_on_a_boundary() -> None:
    blob = "Intro paragraph.\n\n## One\n" + ("alpha " * 80) + "\n\n## Two\n" + ("beta " * 80)
    cut = excerpt_text(blob, limit=220)
    assert cut.startswith("Intro paragraph.")
    assert "Truncated" in cut
    assert len(cut) <= 220


def test_fetch_page_uses_query_and_keeps_cache(tmp_path) -> None:
    page = _long_wiki().encode()

    def fetch(url, timeout, max_bytes, headers=None, body=None, method="GET"):  # noqa: ARG001
        if url.endswith("/robots.txt"):
            return 404, b""
        return 200, page

    client = WebClient(str(tmp_path), fetch=fetch, sleep=lambda _seconds: None)
    focused = client.fetch_page("https://eldenring.wiki.gg/wiki/Malenia", now=3, query="Waterfowl Dance")
    cached = client.fetch_page("https://eldenring.wiki.gg/wiki/Malenia", now=4, focus="Waterfowl Dance")
    assert "Waterfowl Dance is her most dangerous combo" in focused["text"]
    assert cached["text"] == focused["text"]
    assert len(focused["text"]) <= MAX_TEXT
