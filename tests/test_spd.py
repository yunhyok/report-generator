import pytest

from report_generator.core.models import CancelledError
from report_generator.core.spd import infer_site_channel, read_spd


SAMPLE = """Title Synthetic
.Package $Package
.EndPackage
.PartialCkt CAP_0805M_220N ExtNode = 1 2
* Description :0805M/X7R/2.2uF/25V
* Property : C = 2.2[uF]
C1 1 2 1.8u
.EndPartialCkt
.PartialCkt CAP_NULL ExtNode = 1 2
.EndPartialCkt
.Connect C1 CAP_0805M_220N
1 $Package.Node1!!1::U2_POWER
2 $Package.Node2!!2::GROUND_A
.EndC
.Connect C2 CAP_NULL Usage = 0b1000
1 $Package.Node3!!1::U2_POWER
2 $Package.Node4!!2::GROUND_A
.EndC
.Part CAP_0805M_220N Outline = 1mm 0.5mm
.Component C1 2mm -3mm Rotation = 90 StartLayer = Signal$BOTTOM AttachLayer = BottomAir
.Component C2 "" "" StartLayer = Signal$TOP AttachLayer = TopAir
.Port
Port9_C1::fallback Auto GenFromCktInstance="C1"
+ PositiveTerminal $Package.Node1!!1::U2_POWER
+ NegativeTerminal $Package.Node2!!2::GROUND_A
.EndPort
.NetAlias
U2_POWER POWER_ALT
+ POWER_OTHER
.EndNetAlias
.NetList
GROUND_A -> GroundNets
.EndNetList
"""


def test_assignments_geometry_models_ports_and_aliases(tmp_path):
    path = tmp_path / "synthetic.spd"
    path.write_text(SAMPLE, encoding="utf-8")
    data = read_spd(path)
    model = data.models["CAP_0805M_220N"]
    assert model.valid and model.conflict
    assert model.comment_capacitance_f == pytest.approx(2.2e-6)
    assert model.name_capacitance_f == pytest.approx(220e-9)
    assert not data.models["CAP_NULL"].valid
    c = data.components[0]
    assert (c.refdes, c.model_name, c.nets, c.status) == ("C1", "CAP_0805M_220N", ["U2_POWER", "GROUND_A"], "Automatic")
    assert (c.x_mm, c.y_mm, c.rotation, c.side, c.width_mm, c.height_mm) == (2, -3, 90, "Bottom", 1, .5)
    assert data.components[1].status == "Enabled"
    assert data.components[1].x_mm is None
    assert data.aliases["POWER_ALT"] == ["U2_POWER", "POWER_OTHER"]
    assert "GROUND_A" in data.ground_nets
    assert (data.ports[0].index, data.ports[0].net, data.ports[0].site, data.ports[0].channel) == (9, "U2_POWER", "SITE2", "POWER")


@pytest.mark.parametrize("attributes, expected", [
    ('\n+ Checked = 1\n+ USAGE = "0B1000"', "Enabled"),
    (" Usage =\n+ 0b111000 Checked = 1", "Disabled"),
    ("\n+ Usage = 0b1010", "Unknown"),
])
def test_continued_usage_belongs_to_its_connection_header(tmp_path, attributes, expected):
    path = tmp_path / "usage.spd"
    path.write_text(f".Connect C1 CAP{attributes}\n.EndC\n"
                    ".Connect C2 CAP\n1 $Package.Node1::VDD\n+ Usage = 0b111000\n.EndC\n", encoding="utf-8")
    assert [c.status for c in read_spd(path).components] == [expected, "Automatic"]


def test_cancel_source_changes_and_incomplete_input(tmp_path):
    path = tmp_path / "synthetic.spd"
    path.write_text(SAMPLE, encoding="utf-8")
    with pytest.raises(CancelledError):
        read_spd(path, cancel=lambda: True)
    changed = False
    def progress(*args):
        nonlocal changed
        if not changed:
            changed = True
            with path.open("a", encoding="utf-8") as handle:
                handle.write("\n* source edit\n")
    with pytest.raises(ValueError, match="changed"):
        read_spd(path, progress=progress)
    path.write_text(".Connect C1 CAP\n1 $Package.Node1::P\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Unterminated"):
        read_spd(path)


def test_no_identifier_replacement_and_site_patterns(tmp_path):
    path = tmp_path / "synthetic.spd"
    path.write_bytes(SAMPLE.replace("POWER_ALT", "전원").encode("cp949"))
    assert "전원" in read_spd(path).aliases
    path.write_bytes(b".Connect C\xff\xff CAP\n.EndC\n")
    with pytest.raises(ValueError, match="decoded"):
        read_spd(path)
    assert infer_site_channel("SITE12-POWER", "U1_0") == ("SITE12", "POWER")
    assert infer_site_channel("POWER/3", "LGA") == ("SITE3", "POWER")


@pytest.mark.parametrize("net,expected", [
    ("0_POWER_A", ("SITE0", "POWER_A")),
    ("1_POWER_A", ("SITE1", "POWER_A")),
    ("12_POWER_A", ("SITE12", "POWER_A")),
    ("POWER_A", ("", "POWER_A")),
])
def test_numeric_site_prefix_uses_net_not_package_instance(net, expected):
    assert infer_site_channel(net, "LGA1") == expected


@pytest.mark.parametrize("instance", ["", "C1", "LGA", "CONNECTOR1"])
def test_numeric_rail_prefix_without_endpoint_context_is_not_site(instance):
    assert infer_site_channel("12_POWER_A", instance) == ("", "12_POWER_A")


def test_load_port_preserves_raw_net_and_infers_zero_based_site(tmp_path):
    path = tmp_path / "synthetic.spd"
    path.write_text(SAMPLE.replace("U2_POWER", "0_POWER_A").replace(
        'Port9_C1::fallback Auto GenFromCktInstance="C1"',
        'Port9_LGA1::fallback Auto GenFromCktInstance="LGA1"',
    ), encoding="utf-8")
    port = read_spd(path).ports[0]
    assert (port.name, port.instance) == ("Port9_LGA1::fallback", "LGA1")
    assert (port.net, port.site, port.channel) == ("0_POWER_A", "SITE0", "POWER_A")


def test_polygon_part_outline_uses_coordinate_extents(tmp_path):
    path = tmp_path / "synthetic.spd"
    path.write_text(SAMPLE.replace(
        "Outline = 1mm 0.5mm",
        "Outline = -2mm 1mm -1mm 1mm -1mm 2mm 1mm 2mm Tags = synthetic",
    ), encoding="utf-8")
    component = read_spd(path).components[0]
    assert (component.width_mm, component.height_mm) == (3, 1)
    assert component.outline_vertices == ((-2, 1), (-1, 1), (-1, 2), (1, 2))


def test_multiline_part_outline_and_trailing_properties(tmp_path):
    path = tmp_path / "synthetic.spd"
    path.write_text(SAMPLE.replace(
        ".Part CAP_0805M_220N Outline = 1mm 0.5mm",
        ".Part CAP_0805M_220N Height = 1mm\n"
        "+ Outline = -2mm 1mm -1mm 1mm\n"
        "+ -1mm 3mm 4mm 3mm\n"
        "+ Tags = synthetic W3DCktWidth = 0mm",
    ), encoding="utf-8")
    data = read_spd(path)
    component = data.components[0]
    assert (component.width_mm, component.height_mm) == (6, 2)
    assert component.x_mm == 2
    assert component.outline_vertices == ((-2, 1), (-1, 1), (-1, 3), (4, 3))


def test_part_record_at_end_of_file(tmp_path):
    path = tmp_path / "synthetic.spd"
    path.write_text(SAMPLE + ".Part CAP_0805M_220N Outline = 2mm 1mm\n+ Tags = synthetic", encoding="utf-8")
    assert read_spd(path).components[0].width_mm == 2


@pytest.mark.parametrize("outline", ["-1mm 2mm", "0mm 2mm", "1mm 2mm 3mm", "1mm 0mm 1mm 1mm 1mm 2mm"])
def test_invalid_part_outline_rejected(tmp_path, outline):
    path = tmp_path / "synthetic.spd"
    path.write_text(SAMPLE.replace("Outline = 1mm 0.5mm", f"Outline = {outline}"), encoding="utf-8")
    with pytest.raises(ValueError, match="outline"):
        read_spd(path)


def test_invalid_model_scalar_is_not_automatic_active(tmp_path):
    path = tmp_path / "synthetic.spd"
    path.write_text(SAMPLE.replace("C1 1 2 1.8u", "C1 1 2 nan"), encoding="utf-8")
    assert not read_spd(path).models["CAP_0805M_220N"].valid


def test_repeated_decimal_model_name_agrees_with_nominal_comment(tmp_path):
    path = tmp_path / "synthetic.spd"
    path.write_text(SAMPLE.replace("CAP_0805M_220N", "CAP_1005_2_2U_2_2U"), encoding="utf-8")
    model = read_spd(path).models["CAP_1005_2_2U_2_2U"]
    assert model.name_capacitance_f == pytest.approx(2.2e-6)
    assert model.comment_capacitance_f == pytest.approx(2.2e-6)
    assert not model.conflict


def test_resistor_model_unit_name_is_not_capacitance_and_polar_cap_prefix_is_recognized(tmp_path):
    path = tmp_path / "synthetic.spd"
    path.write_text(""".PartialCkt SWITCH_100U ExtNode = 1 2
RS1 1 2 1u
.EndPartialCkt
.PartialCkt CAPACITOR_POL_1M ExtNode = 1 2
C1 1 2 1m
.EndPartialCkt
.Connect Q1 SWITCH_100U
1 $Package.Node1::POWER
2 $Package.Node2::GND
.EndC
.Connect TC1 CAPACITOR_POL_1M Usage = 0b111000
1 $Package.Node3::POWER
2 $Package.Node4::GND
.EndC
""", encoding="utf-8")
    data = read_spd(path)
    assert data.models["SWITCH_100U"].capacitance_f is None
    assert not data.components[0].is_cap
    assert data.components[1].is_cap
    assert data.components[1].status == "Disabled"


@pytest.mark.parametrize("model_name,body", [
    ("GENERIC_100U", ""),
    ("CAP_GENERIC_100U", "R1 1 2 1u"),
    ("GENERIC_100U", "* Property : C = 100[uF]\nR1 1 2 1u"),
])
def test_explicit_capacitance_evidence_and_empty_models_keep_nominal_value(tmp_path, model_name, body):
    path = tmp_path / "synthetic.spd"
    path.write_text(f".PartialCkt {model_name} ExtNode = 1 2\n{body}\n.EndPartialCkt\n", encoding="utf-8")
    assert read_spd(path).models[model_name].capacitance_f == pytest.approx(100e-6)


def test_referenced_surface_pads_rotation_offsets_and_pin_bounds(tmp_path):
    geometry = """  Node1!!1::U2_POWER X = 10mm Y = 20mm Layer = Signal$TOP PadStack = RECT AbsoluteRotation = 90
Node2!!2::GROUND_A X = 12mm Y = 20mm Layer = Signal$TOP PadStack = ROUND
Node3!!1::U2_POWER X = 5mm Y = 7mm Layer = Signal$BOTTOM PadStack = POLY
Node4!!2::GROUND_A X = 100mm Y = 100mm Layer = Signal$INNER PadStack = ROUND
Node999!!9::UNUSED X = 1000mm Y = 1000mm Layer = Signal$TOP PadStack = ROUND
.PadStackDef RECT
.PadDef Signal$TOP
Regular Box 2mm 1mm offSetX = 1mm offSetY = 0mm
Anti Box 200mm 200mm
.EndPadDef
.PadDef Signal$BOTTOM
Regular Square 1mm
.EndPadDef
.EndPadStackDef
.PadStackDef ROUND
.PadDef DefaultLibLayer
Regular Circle 0.25mm
Anti Polygon -10mm -10mm 10mm -10mm
+ 0mm 10mm
.EndPadDef
.EndPadStackDef
.PadStackDef POLY
.PadDef Signal$BOTTOM
Regular Polygon -1mm -1mm 1mm -1mm
+ 0mm 1mm
.EndPadDef
.EndPadStackDef
"""
    path = tmp_path / "synthetic.spd"
    path.write_text(geometry + SAMPLE, encoding="utf-8")
    data = read_spd(path)
    c1, c2 = data.components
    assert len(c1.pads) == 3
    top = next(p for p in c1.pads if p.node.startswith("Node1") and p.side == "Top")
    assert (top.x_mm, top.y_mm, top.rotation) == (10, 21, 90)
    assert top.shape.width_mm == 2 and top.shape.height_mm == 1
    circle = next(p for p in c1.pads if p.shape.kind == "Circle")
    assert circle.shape.width_mm == .5
    assert c1.pin_bounds == pytest.approx((9.5, 19.5, 12.25, 22))
    assert len(c2.pads) == 1 and c2.pads[0].side == "Bottom"
    assert len(c2.pads[0].shape.vertices) == 3
    assert c2.pin_bounds == (4, 6, 6, 8)
    assert c2.x_mm is None


def test_unknown_pad_shape_is_skipped_and_geometry_pass_can_cancel(tmp_path):
    path = tmp_path / "synthetic.spd"
    path.write_text("""Node1!!1::U2_POWER X = 10mm Y = 20mm Layer = Signal$TOP PadStack = CUSTOM
.PadStackDef CUSTOM
.PadDef Signal$TOP
Regular VendorShape proprietary=token
.EndPadDef
.EndPadStackDef
""" + SAMPLE, encoding="utf-8")
    data = read_spd(path)
    assert not data.components[0].pads
    assert data.components[0].pin_bounds == (10, 20, 10, 20)
    assert any("지원하지 않는 형상" in warning for warning in data.warnings)
    cancelled = False
    def progress(stage, *args):
        nonlocal cancelled
        cancelled = stage == "SPD 패드 분석"
    with pytest.raises(CancelledError):
        read_spd(path, progress=progress, cancel=lambda: cancelled)


def test_double_stack_models_detected_from_name_and_comments_without_conflict(tmp_path):
    path = tmp_path / "double-stack.spd"
    path.write_text(""".PartialCkt CAP_100N_4U7F ExtNode = 1 2
* Double-stack SPICE model
* Property : C = 0.1[uF]
* Property : C = 4.70e+00[uF]
C1 1 2 100n
C2 1 2 4.7u
.EndPartialCkt
.PartialCkt CAP_100N_1UF ExtNode = 1 2
C1 1 2 100n
.EndPartialCkt
.PartialCkt CAP_4U7F_100N ExtNode = 1 2
C1 1 2 100n
.EndPartialCkt
.Connect C1 CAP_100N_4U7F
1 $Package.Node1::POWER
2 $Package.Node2::GND
.EndC
.Connect C2 CAP_100N_1UF
1 $Package.Node3::POWER
2 $Package.Node4::GND
.EndC
.Connect C3 CAP_4U7F_100N
1 $Package.Node5::POWER
2 $Package.Node6::GND
.EndC
""", encoding="utf-8")
    data = read_spd(path)
    m4 = data.models["CAP_100N_4U7F"]
    m1 = data.models["CAP_100N_1UF"]
    m_rev = data.models["CAP_4U7F_100N"]
    assert m4.double_stack and not m4.conflict and m4.capacitance_f == pytest.approx((1e-7, 4.7e-6))
    assert m1.double_stack and not m1.conflict and m1.capacitance_f == pytest.approx((1e-7, 1e-6))
    assert m_rev.double_stack and not m_rev.conflict and m_rev.capacitance_f == pytest.approx((4.7e-6, 1e-7))
    assert any("Double Stack" in w and "하단 100nF / 상단 4.7uF" in w and "하단 4.7uF / 상단 100nF" in w for w in data.warnings)
    assert not any("conflicting" in w or "disagree" in w for w in data.warnings)
