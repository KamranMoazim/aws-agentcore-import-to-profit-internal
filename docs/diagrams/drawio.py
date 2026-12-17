"""Small draw.io writer for TrueMargin's diagrams: AWS4 icons, groups, notes, numbered edges."""
from pathlib import Path
from xml.sax.saxutils import escape

OUT = Path(__file__).resolve().parent

COLORS = {
    "cognito": "#DD344C", "secrets_manager": "#DD344C", "key_management_service": "#DD344C", "waf": "#DD344C",
    "lambda": "#ED7100", "ecr": "#ED7100",
    "codebuild": "#C925D1",
    "dynamodb": "#C925D1", "aurora": "#C925D1", "rds": "#C925D1",
    "bedrock_agentcore": "#01A88D", "bedrock": "#01A88D", "textract": "#01A88D",
    "cloudwatch_2": "#E7157B", "cloudformation": "#E7157B", "systems_manager": "#E7157B", "appconfig": "#E7157B",
    "api_gateway": "#E7157B", "eventbridge": "#E7157B", "sns": "#E7157B", "step_functions": "#E7157B",
    "simple_email_service": "#DD344C",
    "cloudfront": "#8C4FFF",
    "simple_storage_service": "#7AA116",
    "budgets": "#7AA116",
    "sqs": "#E7157B",
}

ICON = (
    "sketch=0;outlineConnect=0;fontColor=#232F3E;gradientColor=none;fillColor={color};"
    "strokeColor=#ffffff;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;"
    "html=1;fontSize=12;fontStyle=0;aspect=fixed;shape=mxgraph.aws4.resourceIcon;"
    "resIcon=mxgraph.aws4.{icon};labelBackgroundColor=#FFFFFF;"
)
CLIENT = (
    "sketch=0;outlineConnect=0;fontColor=#232F3E;gradientColor=none;fillColor=#232F3E;strokeColor=none;"
    "dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;"
    "fontStyle=0;aspect=fixed;shape=mxgraph.aws4.client;labelBackgroundColor=#FFFFFF;"
)
_GROUP = (
    "points=[[0,0],[0.25,0],[0.5,0],[0.75,0],[1,0],[1,0.25],[1,0.5],[1,0.75],[1,1],[0.75,1],[0.5,1],"
    "[0.25,1],[0,1],[0,0.75],[0,0.5],[0,0.25]];outlineConnect=0;gradientColor=none;html=1;whiteSpace=wrap;"
    "fontSize=12;fontStyle=0;container=0;pointerEvents=0;collapsible=0;recursiveResize=0;"
    "shape=mxgraph.aws4.group;verticalAlign=top;align=left;spacingLeft=30;dashed=0;"
)
CLOUD = _GROUP + "grIcon=mxgraph.aws4.group_aws_cloud_alt;strokeColor=#232F3E;fillColor=none;fontColor=#232F3E;"
VPC = _GROUP + "grIcon=mxgraph.aws4.group_vpc2;strokeColor=#8C4FFF;fillColor=none;fontColor=#8C4FFF;"
PRIVATE_SUBNET = _GROUP + "grIcon=mxgraph.aws4.group_private_subnet;strokeColor=#00A4A6;fillColor=#E6F6F7;fontColor=#147EBA;"
EXTERNAL = (
    "rounded=1;arcSize=10;whiteSpace=wrap;html=1;fillColor=#FFFFFF;strokeColor=#545B64;dashed=1;"
    "dashPattern=6 4;fontColor=#232F3E;fontSize=12;fontStyle=1;"
)
NOTE = ("rounded=1;arcSize=12;whiteSpace=wrap;html=1;fillColor=#F2F3F3;strokeColor=#D5DBDB;fontColor=#232F3E;"
        "fontSize=11;align=left;spacingLeft=8;spacingRight=8;")
TITLE = "text;html=1;fontSize=22;fontStyle=1;fontColor=#232F3E;align=left;verticalAlign=middle;"
SUBTITLE = "text;html=1;fontSize=14;fontColor=#545B64;align=left;verticalAlign=middle;"
EDGE = (
    "edgeStyle=orthogonalEdgeStyle;rounded=1;orthogonalLoop=1;jettySize=auto;html=1;strokeColor=#545B64;"
    "strokeWidth=1.5;endArrow=block;endFill=1;endSize=6;fontSize=11;fontColor=#232F3E;labelBackgroundColor=#FFFFFF;"
)
DASHED = "dashed=1;dashPattern=6 4;"
BADGE = (
    "rounded=1;arcSize=50;whiteSpace=wrap;html=1;fillColor=#232F3E;strokeColor=#FFFFFF;strokeWidth=2;"
    "fontColor=#FFFFFF;fontStyle=1;fontSize=11;"
)


class Diagram:
    def __init__(self, name: str, width: int, height: int, bare: bool = False, out: Path | None = None):
        """bare=True leaves out the title and notes (used for article covers)."""
        self.name, self.width, self.height = name, width, height
        self.bare = bare
        self.out = out or OUT
        self.cells: list[str] = []
        self.count = 0

    def _id(self, prefix: str) -> str:
        self.count += 1
        return f"{prefix}{self.count}"

    def vertex(self, value: str, style: str, x: int, y: int, w: int, h: int, cid: str | None = None) -> str:
        cid = cid or self._id("v")
        self.cells.append(
            f'<mxCell id="{cid}" value="{escape(value, {chr(34): "&quot;"})}" style="{style}" vertex="1" parent="1">'
            f'<mxGeometry x="{x}" y="{y}" width="{w}" height="{h}" as="geometry"/></mxCell>')
        return cid

    def title(self, title: str, subtitle: str) -> None:
        if self.bare:
            return
        self.vertex(title, TITLE, 40, 20, self.width - 80, 36)
        self.vertex(subtitle, SUBTITLE, 40, 56, self.width - 80, 24)

    def icon(self, cid: str, label: str, icon: str, x: int, y: int, side: str = "bottom") -> str:
        style = ICON.format(color=COLORS[icon], icon=icon)
        if side in ("left", "right"):
            style = style.replace("verticalLabelPosition=bottom;verticalAlign=top;align=center;",
                                  f"labelPosition={side};verticalLabelPosition=middle;verticalAlign=middle;"
                                  f"align={'left' if side == 'right' else 'right'};")
        return self.vertex(label, style, x, y, 60, 60, cid)

    def client(self, cid: str, label: str, x: int, y: int) -> str:
        return self.vertex(label, CLIENT, x, y, 60, 60, cid)

    def note(self, html: str, x: int, y: int, w: int, h: int) -> str | None:
        if self.bare:
            return None
        return self.vertex(html, NOTE, x, y, w, h)

    def edge(self, src: str, dst: str, label: str = "", badge: str = "", dashed: bool = False,
             exit_: tuple | None = None, entry: tuple | None = None, points: list | None = None,
             badge_at: float = -0.55) -> str:
        eid = self._id("e")
        style = EDGE + (DASHED if dashed else "")
        if exit_:
            style += f"exitX={exit_[0]};exitY={exit_[1]};exitDx=0;exitDy=0;"
        if entry:
            style += f"entryX={entry[0]};entryY={entry[1]};entryDx=0;entryDy=0;"
        pts = ""
        if points:
            pts = '<Array as="points">' + "".join(f'<mxPoint x="{px}" y="{py}"/>' for px, py in points) + "</Array>"
        self.cells.append(
            f'<mxCell id="{eid}" value="{escape(label)}" style="{style}" edge="1" parent="1" source="{src}" target="{dst}">'
            f'<mxGeometry relative="1" as="geometry">{pts}</mxGeometry></mxCell>')
        if badge:
            self.cells.append(
                f'<mxCell id="{eid}b" value="{badge}" style="{BADGE}" vertex="1" connectable="0" parent="{eid}">'
                f'<mxGeometry x="{badge_at}" width="22" height="22" relative="1" as="geometry">'
                f'<mxPoint x="-11" y="-11" as="offset"/></mxGeometry></mxCell>')
        return eid

    def write(self) -> Path:
        xml = (
            f'<mxfile host="app.diagrams.net"><diagram id="{self.name}" name="{self.name}">'
            f'<mxGraphModel dx="1400" dy="900" grid="1" gridSize="10" guides="1" tooltips="1" connect="1" arrows="1" '
            f'fold="1" page="1" pageScale="1" pageWidth="{self.width}" pageHeight="{self.height}" background="#FFFFFF" '
            f'math="0" shadow="0"><root><mxCell id="0"/><mxCell id="1" parent="0"/>{"".join(self.cells)}</root>'
            f'</mxGraphModel></diagram></mxfile>\n')
        path = self.out / f"{self.name}{'-bare' if self.bare else ''}.drawio"
        path.write_text(xml)
        return path
