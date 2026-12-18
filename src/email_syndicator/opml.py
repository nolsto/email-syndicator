"""OPML 2.0 document builder: the feed collection served at / and /feeds.opml."""

import email.utils
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, datetime


@dataclass(frozen=True)
class Outline:
    """One feed subscription line in the OPML document."""

    text: str  # title shown by readers (Maildir path basename)
    xml_url: str  # absolute URL of the feed document


def render_opml(
    outlines: list[Outline], *, title: str = "Feeds", now: datetime | None = None
) -> str:
    """Render the OPML 2.0 collection document for the given feeds."""
    now = now or datetime.now(UTC)
    opml = ET.Element("opml", {"version": "2.0"})
    head = ET.SubElement(opml, "head")
    ET.SubElement(head, "title").text = title
    # The OPML spec wants an RFC 822 date here.
    ET.SubElement(head, "dateCreated").text = email.utils.format_datetime(now)
    body = ET.SubElement(opml, "body")
    for outline in outlines:
        ET.SubElement(
            body,
            "outline",
            {"type": "atom", "text": outline.text, "xmlUrl": outline.xml_url},
        )
    ET.indent(opml)
    return ET.tostring(opml, encoding="utf-8", xml_declaration=True).decode()
