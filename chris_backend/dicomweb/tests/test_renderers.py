"""Unit tests for dicomweb.renderers: DICOM JSON Model encoding (PS3.18 §F) and
the DRF renderer wiring for dicomweb views.
"""

import json
from datetime import date, datetime, time, timedelta, timezone

from django.test import SimpleTestCase
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from dicomweb.dicomnative import DicomAttribute, dataset
from dicomweb.renderers import (
    ApplicationJsonDicomRenderer,
    DicomJsonEncoder,
    DicomJsonRenderer,
    DicomWebRendererMixin,
)


class DicomJsonEncoderTest(SimpleTestCase):
    """Temporal wire-string encoding, including fractional seconds."""

    def _encode(self, obj):
        return json.loads(json.dumps(obj, cls=DicomJsonEncoder))

    def test_datetime_with_microseconds(self):
        self.assertEqual(
            self._encode(datetime(2023, 1, 2, 14, 30, 5, 123456)),
            "20230102143005.123456",
        )

    def test_time_with_microseconds(self):
        self.assertEqual(self._encode(time(14, 30, 5, 123456)), "143005.123456")

    def test_tz_aware_datetime_gets_offset_suffix(self):
        # DICOM DT "&ZZXX" UTC-offset suffix (§F / PS3.5 DT VR).
        east = datetime(2023, 1, 2, 14, 30, 5, tzinfo=timezone(timedelta(hours=5)))
        self.assertEqual(self._encode(east), "20230102143005+0500")
        west = datetime(
            2023,
            1,
            2,
            14,
            30,
            5,
            123456,
            tzinfo=timezone(timedelta(hours=-4, minutes=-30)),
        )
        self.assertEqual(self._encode(west), "20230102143005.123456-0430")

    def test_naive_datetime_has_no_offset(self):
        self.assertEqual(
            self._encode(datetime(2023, 1, 2, 14, 30, 5)), "20230102143005"
        )

    def test_unknown_type_defers_to_drf_encoder(self):
        # A type this encoder does not handle falls through to DRF's encoder,
        # which serializes a set as a JSON array.
        self.assertEqual(self._encode({"X"}), ["X"])

    def test_dicom_attribute_not_serializable(self):
        # The encoder does not render attributes: _render_dataset is the
        # single owner of the JSON Model rules, so an attribute reaching the
        # encoder directly fails instead of being emitted without them
        # (e.g. IS '42' as a string).
        with self.assertRaises(TypeError):
            self._encode(DicomAttribute("00200013", "IS", value=["42"]))


class DicomJsonRendererTest(SimpleTestCase):
    """The renderer applies all DICOM JSON Model encoding (PS3.18 §F)."""

    def _render(self, data):
        raw = DicomJsonRenderer().render(data)
        self.assertIsInstance(raw, bytes)
        return json.loads(raw.decode("utf-8"))

    def _element(self, tag, vr, value):
        return self._render(dataset([(tag, vr, value)]))[0][tag]

    def test_single_dataset_wrapped_in_array(self):
        parsed = self._render(dataset([("00100010", "PN", "DOE^JANE")]))
        self.assertEqual(
            parsed,
            [{"00100010": {"vr": "PN", "Value": [{"Alphabetic": "DOE^JANE"}]}}],
        )

    def test_bare_attribute_wrapped_in_array(self):
        # A bare DicomAttribute is a one-attribute dataset — still an array.
        parsed = self._render(DicomAttribute("00080060", "CS", value=["CT"]))
        self.assertEqual(parsed, [{"00080060": {"vr": "CS", "Value": ["CT"]}}])

    def test_scalar_value_rendered_as_single_element_list(self):
        # A hand-built DicomAttribute with an unwrapped scalar value still
        # renders as a one-element Value array.
        parsed = self._render(
            [
                DicomAttribute("00080060", "CS", value="CT"),
                DicomAttribute(
                    "00100010", "PN", person_name={"Alphabetic": "DOE^JANE"}
                ),
            ]
        )
        self.assertEqual(
            parsed,
            [
                {
                    "00080060": {"vr": "CS", "Value": ["CT"]},
                    "00100010": {"vr": "PN", "Value": [{"Alphabetic": "DOE^JANE"}]},
                }
            ],
        )

    def test_pn_encoded_as_alphabetic_object(self):
        self.assertEqual(
            self._element("00100010", "PN", "DOE^JANE"),
            {"vr": "PN", "Value": [{"Alphabetic": "DOE^JANE"}]},
        )

    def test_multi_valued_pn_rendered_as_array_of_objects(self):
        self.assertEqual(
            self._element("00100010", "PN", ["DOE^JANE", "SMITH^JOHN"]),
            {
                "vr": "PN",
                "Value": [{"Alphabetic": "DOE^JANE"}, {"Alphabetic": "SMITH^JOHN"}],
            },
        )

    def test_delimiter_only_pn_rendered(self):
        # "^^^^": a present all-empty-components group → its raw string,
        # per §F.2.2 (aligned with the Data Element representation, as
        # pydicom). "==": all component groups absent → an empty object
        # element — Value Length ≠ 0, so the element is kept rather than
        # the attribute omitted (§F.2.5 reserves omission for length 0).
        self.assertEqual(
            self._element("00100010", "PN", "^^^^"),
            {"vr": "PN", "Value": [{"Alphabetic": "^^^^"}]},
        )
        self.assertEqual(
            self._element("00100010", "PN", "=="),
            {"vr": "PN", "Value": [{}]},
        )

    def test_cs_single_and_multi(self):
        self.assertEqual(self._element("00080060", "CS", "CT")["Value"], ["CT"])
        self.assertEqual(
            self._element("00080060", "CS", ["CT", "MR"])["Value"], ["CT", "MR"]
        )

    def test_integer_vrs_encoded_as_int(self):
        # IS/US/SV/UV (and UL/SL/SS) → JSON integer (pydicom INT_VR minus AT).
        for tag, vr in [
            ("00200013", "IS"),
            ("00280010", "US"),
            ("00000000", "SV"),
            ("00000000", "UV"),
        ]:
            value = self._element(tag, vr, "42")["Value"]
            self.assertEqual(value, [42])
            self.assertIsInstance(value[0], int)

    def test_float_vrs_encoded_as_float(self):
        # DS/FL/FD → JSON float. §F.2.3 lists DS/IS/SV/UV as "Number or String";
        # per the atlas QIDO reference we follow pydicom and emit numbers, so a
        # DS decimal string is coerced to float (precision not preserved).
        self.assertEqual(self._element("00189306", "FD", "2.5")["Value"], [2.5])
        value = self._element("00181164", "DS", "3.140000")["Value"]
        self.assertEqual(value, [3.14])
        self.assertIsInstance(value[0], float)

    def test_at_encoded_as_hex_string(self):
        # AT is in pydicom INT_VR but DICOM JSON encodes it as an 8-char hex
        # string. Tag() makes it idempotent across int / hex-string / tuple input.
        self.assertEqual(
            self._element("00280009", "AT", 0x00100010)["Value"], ["00100010"]
        )
        self.assertEqual(
            self._element("00280009", "AT", "00100010")["Value"], ["00100010"]
        )

    def test_binary_vr_rejected(self):
        # Bulk data must not reach the QIDO surface; rejected here, not in the
        # native builder. Fires even for an empty binary attribute.
        for vr in ("OW", "OV", "OB", "UN"):
            with self.assertRaises(ValueError):
                self._render(dataset([("7FE00010", vr, b"\x00")]))
        with self.assertRaises(ValueError):
            self._render(dataset([("7FE00010", "OW", None)]))

    def test_bulk_data_rejected_for_any_vr(self):
        # BulkDataURI / InlineBinary are not emitted until WADO-RS (§F.2.6,
        # §F.2.7): an attribute carrying either raises, even on a string VR,
        # rather than silently losing its value.
        with self.assertRaises(ValueError):
            self._render([DicomAttribute("00081196", "UT", bulk_data="http://x/bulk")])
        with self.assertRaises(ValueError):
            self._render([DicomAttribute("00081196", "UT", inline_binary=b"\x00\x01")])

    def test_string_vrs_not_rejected_as_binary(self):
        # UR/UC/UT are string VRs, not binary. RetrieveURL (0008,1190) is VR UR,
        # a standard QIDO return attribute — must render as a string.
        self.assertEqual(
            self._element("00081190", "UR", "http://x")["Value"], ["http://x"]
        )
        self.assertEqual(self._element("00081196", "UT", "t")["Value"], ["t"])
        self.assertEqual(self._element("00080104", "UC", "c")["Value"], ["c"])

    def test_sq_empty_omits_value(self):
        # SQ is a structured VR, not binary — an empty sequence just omits Value.
        self.assertEqual(self._element("00081115", "SQ", None), {"vr": "SQ"})

    def test_sq_renders_nested_datasets(self):
        # §F.2.2: a sequence Value is an array of DICOM JSON objects, one per
        # item; each item is a dataset (list[DicomAttribute]) rendered recursively.
        item = dataset([("00080060", "CS", "CT"), ("0020000E", "UI", "1.2.3")])
        self.assertEqual(
            self._element("00081115", "SQ", [item]),
            {
                "vr": "SQ",
                "Value": [
                    {
                        "00080060": {"vr": "CS", "Value": ["CT"]},
                        "0020000E": {"vr": "UI", "Value": ["1.2.3"]},
                    }
                ],
            },
        )

    def test_sq_multiple_items_and_empty_item(self):
        # Multiple items preserved in order; an empty item → {} (§F.2.5).
        item = dataset([("00080060", "CS", "CT")])
        self.assertEqual(
            self._element("00081115", "SQ", [item, []])["Value"],
            [{"00080060": {"vr": "CS", "Value": ["CT"]}}, {}],
        )

    def test_sq_bare_item_dataset_rendered_as_single_item(self):
        # A bare item dataset is wrapped as one sequence item.
        item = dataset([("00080060", "CS", "CT")])
        self.assertEqual(
            self._element("00081115", "SQ", item)["Value"],
            [{"00080060": {"vr": "CS", "Value": ["CT"]}}],
        )

    def test_sq_explicit_empty_item_rendered_as_empty_object(self):
        # [[]] is one empty item → Value: [{}] (§F.2.5) — distinct from an
        # empty sequence, which omits Value entirely.
        self.assertEqual(
            self._element("00081115", "SQ", [[]]),
            {"vr": "SQ", "Value": [{}]},
        )

    def test_sq_nested_sequence(self):
        # Recursion: a sequence item that itself contains a sequence.
        inner = dataset([("00080060", "CS", "CT")])
        outer_item = dataset([("00081140", "SQ", [inner])])  # ReferencedImageSequence
        self.assertEqual(
            self._element("00081115", "SQ", [outer_item])["Value"],
            [
                {
                    "00081140": {
                        "vr": "SQ",
                        "Value": [{"00080060": {"vr": "CS", "Value": ["CT"]}}],
                    }
                }
            ],
        )

    def test_temporal_values_rendered_as_wire_strings(self):
        (parsed,) = self._render(
            dataset(
                [
                    ("00080020", date(2023, 1, 2)),
                    ("00080030", time(14, 30, 5)),
                    ("0008002A", datetime(2023, 1, 2, 14, 30, 5)),  # DT
                ]
            )
        )
        self.assertEqual(parsed["00080020"], {"vr": "DA", "Value": ["20230102"]})
        self.assertEqual(parsed["00080030"], {"vr": "TM", "Value": ["143005"]})
        self.assertEqual(parsed["0008002A"], {"vr": "DT", "Value": ["20230102143005"]})

    def test_attributes_sorted_lexicographically(self):
        # §F.2.2 "shall": attribute objects ordered by property name ascending,
        # regardless of construction order. json.loads preserves document
        # order, so asserting on the key sequence really checks the wire form.
        (parsed,) = self._render(
            dataset(
                [
                    ("0020000D", "UI", "1.2.3"),  # StudyInstanceUID
                    ("00100010", "PN", "DOE^JANE"),  # PatientName
                    ("00080020", "DA", date(2023, 1, 1)),
                ]
            )
        )
        self.assertEqual(list(parsed), ["00080020", "00100010", "0020000D"])

    def test_nested_sequence_items_sorted_lexicographically(self):
        # SQ items recurse through _render_dataset, so nested attribute
        # objects are sorted too.
        item = dataset(
            [
                ("0020000E", "UI", "1.2.3.4"),  # SeriesInstanceUID
                ("00080060", "CS", "CT"),
            ]
        )
        (parsed,) = self._render(dataset([("00081115", "SQ", [item])]))
        self.assertEqual(list(parsed["00081115"]["Value"][0]), ["00080060", "0020000E"])

    def test_preformatted_temporal_string_passes_through(self):
        self.assertEqual(
            self._element("00080020", "DA", "20230102")["Value"], ["20230102"]
        )

    def test_datetime_narrowed_to_date_for_da(self):
        # A datetime supplied for a DA attribute is narrowed to its date —
        # the full 14-char DT wire form is not a valid DA value.
        self.assertEqual(
            self._element("00080020", "DA", datetime(2023, 1, 2, 14, 30, 5))["Value"],
            ["20230102"],
        )
        self.assertEqual(
            self._element("00080020", "DA", datetime(2023, 1, 2, 14, 30, 5, 123456))[
                "Value"
            ],
            ["20230102"],
        )

    def test_datetime_narrowed_to_time_for_tm(self):
        # A datetime supplied for a TM attribute is narrowed to its time;
        # fractional seconds are preserved per the TM wire form.
        self.assertEqual(
            self._element("00080030", "TM", datetime(2023, 1, 2, 14, 30, 5))["Value"],
            ["143005"],
        )
        self.assertEqual(
            self._element("00080030", "TM", datetime(2023, 1, 2, 14, 30, 5, 123456))[
                "Value"
            ],
            ["143005.123456"],
        )

    def test_date_in_dt_keeps_day_precision(self):
        # A date supplied for a DT attribute renders as YYYYMMDD. PS3.5 §6.2:
        # "Trailing null components of Date Time indicate that the Value is
        # not precise to the precision of those components" — a valid DT
        # precise to the day (as pydicom emits it). Widening to midnight
        # would claim a precision the value does not have.
        self.assertEqual(
            self._element("0008002A", "DT", date(2023, 1, 2))["Value"],
            ["20230102"],
        )

    def test_empty_attribute_omits_value_key(self):
        for empty in (None, "", []):
            element = self._element("00100010", "PN", empty)
            self.assertEqual(element, {"vr": "PN"})
            self.assertNotIn("Value", element)

    def test_multivalued_empty_element_rendered_as_json_null(self):
        # §F.2.5: empty elements are null, not dropped and never "".
        self.assertEqual(
            self._element("00080060", "CS", ["CT", "", "MR"])["Value"],
            ["CT", None, "MR"],
        )

    def test_all_empty_multivalue_preserves_multiplicity_as_nulls(self):
        # §F.2.5: a multi-valued attribute with one or more empty values keeps
        # them as null array elements — VM and position preserved even when
        # every element is empty (Value Length > 0 in the binary encoding).
        self.assertEqual(
            self._element("00080060", "CS", ["", None])["Value"],
            [None, None],
        )
        self.assertEqual(
            self._element("00080060", "CS", ["", ""])["Value"],
            [None, None],
        )

    def test_single_empty_multivalue_element_is_empty_attribute(self):
        # A single empty element is VM=1 with Value Length 0 — an empty
        # attribute (§F.2.5), not a one-element [null] array.
        element = self._element("00080060", "CS", [""])
        self.assertEqual(element, {"vr": "CS"})
        self.assertNotIn("Value", element)

    def test_non_numeric_value_raises_at_render(self):
        # Bad data for a numeric VR fails during serialization, not silently.
        with self.assertRaises(ValueError):
            self._render(dataset([("00200013", "IS", "not-a-number")]))

    def test_multiple_datasets(self):
        # §F.2.1: multiple results are a single top-level array of JSON
        # objects — one object per dataset, no extra nesting.
        parsed = self._render(
            [
                dataset([("00080060", "CT")]),
                dataset([("00080060", "MR")]),
            ]
        )
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["00080060"]["Value"], ["CT"])
        self.assertEqual(parsed[1]["00080060"]["Value"], ["MR"])

    def test_empty_result_is_empty_array(self):
        self.assertEqual(self._render([]), [])

    def test_non_list_payload_passed_through(self):
        # A non-list payload (e.g. a DRF error dict) is passed through untouched
        # rather than treated as a dataset — avoids a KeyError on data[0].
        self.assertEqual(self._render({"detail": "not found"}), {"detail": "not found"})

    def test_list_shaped_error_payload_passed_through(self):
        # DRF's ValidationError('msg') yields a list-shaped payload; it is
        # not a list of datasets and must pass through unchanged, not crash
        # into _render_dataset.
        self.assertEqual(self._render(["bad tag"]), ["bad tag"])

    def test_list_of_plain_dicts_passed_through(self):
        self.assertEqual(
            self._render([{"detail": "x"}, {"detail": "y"}]),
            [{"detail": "x"}, {"detail": "y"}],
        )

    def test_dataset_nested_in_dict_payload_rendered_as_single_object(self):
        # The paginated shape: DRF wraps the datasets in a dict. Each
        # embedded dataset renders as a single tag→attribute object (§F.2.2)
        # — never a list of encoded attributes. Multi-attribute on purpose:
        # a merged object is distinguishable from a list of attribute
        # objects only with two or more attributes.
        ds = dataset([("00080060", "CS", "CT"), ("00200013", "IS", "42")])
        parsed = self._render({"count": 1, "next": None, "results": [ds]})
        self.assertEqual(parsed["count"], 1)
        self.assertIsNone(parsed["next"])
        self.assertEqual(
            parsed["results"],
            [
                {
                    "00080060": {"vr": "CS", "Value": ["CT"]},
                    "00200013": {"vr": "IS", "Value": [42]},
                }
            ],
        )

    def test_list_of_datasets_nested_in_dict_payload(self):
        parsed = self._render(
            {
                "results": [
                    dataset([("00080060", "CS", "CT")]),
                    dataset([("00080060", "CS", "MR")]),
                ]
            }
        )
        self.assertEqual(
            parsed["results"],
            [
                {"00080060": {"vr": "CS", "Value": ["CT"]}},
                {"00080060": {"vr": "CS", "Value": ["MR"]}},
            ],
        )

    def test_dataset_as_dict_value_rendered_as_single_object(self):
        # A dataset as a bare dict value (not inside a list) — one object.
        parsed = self._render({"patient": dataset([("00080060", "CS", "CT")])})
        self.assertEqual(parsed["patient"], {"00080060": {"vr": "CS", "Value": ["CT"]}})

    def test_bare_attribute_nested_in_dict_payload(self):
        parsed = self._render(
            {
                "patient": DicomAttribute(
                    "00100010", "PN", person_name=[{"Alphabetic": "DOE^JANE"}]
                )
            }
        )
        self.assertEqual(
            parsed["patient"],
            {"00100010": {"vr": "PN", "Value": [{"Alphabetic": "DOE^JANE"}]}},
        )

    def test_tuple_of_datasets_rendered_as_flat_array(self):
        # Degenerate payload shape, but tags must not be lost (review #1c).
        ds = dataset([("00080060", "CS", "CT")])
        parsed = self._render((ds, ds))
        self.assertEqual(
            parsed,
            [
                {"00080060": {"vr": "CS", "Value": ["CT"]}},
                {"00080060": {"vr": "CS", "Value": ["CT"]}},
            ],
        )

    def test_attribute_in_unwalked_container_fails_loudly(self):
        # Only lists, tuples and dicts are walked. An attribute inside any
        # other iterable reaches the encoder, which refuses it rather than
        # emitting it without the JSON Model rules (an IS '42' as a string,
        # a binary VR as InlineBinary).
        attr = DicomAttribute("00200013", "IS", value=["42"])
        with self.assertRaises(TypeError):
            self._render({"results": (a for a in [attr])})


class ApplicationJsonDicomRendererTest(SimpleTestCase):
    """The application/json alias advertises the parent's exact bytes."""

    def test_media_type_and_format(self):
        self.assertEqual(ApplicationJsonDicomRenderer.media_type, "application/json")
        self.assertEqual(ApplicationJsonDicomRenderer.format, "json")

    def test_bytes_identical_to_parent(self):
        payload = dataset([("00080060", "CS", "CT"), ("00200013", "IS", "42")])
        self.assertEqual(
            ApplicationJsonDicomRenderer().render(payload),
            DicomJsonRenderer().render(payload),
        )


class DicomWebRendererMixinTest(SimpleTestCase):
    """A view with the mixin gets the full QIDO Accept matrix with no
    configuration: renderer_classes are assigned (never appended to
    DEFAULT_RENDERER_CLASSES), so DRF's built-in JSONRenderer — which
    cannot serialize a DicomAttribute payload — is absent, and
    application/json (via Accept, ?format=json or a .json format-suffix
    route) is served by the alias (§10.6.2).
    """

    expected_body = [
        {
            "00080060": {"vr": "CS", "Value": ["CT"]},
            "00200013": {"vr": "IS", "Value": [42]},
        }
    ]

    def setUp(self):
        class DicomView(DicomWebRendererMixin, APIView):
            def get(self, request, *args, **kwargs):
                return Response(
                    dataset(
                        [
                            ("00080060", "CS", "CT"),
                            ("00200013", "IS", "42"),
                        ]
                    )
                )

        self.view_class = DicomView
        # Instance attribute: a class attribute would bind self.view into a
        # method of the test case and hijack its first argument.
        self.view = DicomView.as_view()
        self.factory = APIRequestFactory()

    def _get(self, accept=None, path="/", **view_kwargs):
        extra = {"HTTP_ACCEPT": accept} if accept is not None else {}
        response = self.view(self.factory.get(path, **extra), **view_kwargs)
        response.render()
        return response

    def test_renderer_classes_assigned_not_appended(self):
        # The mixin overrides APIView's defaults with the exact renderer set.
        self.assertEqual(
            self.view_class.renderer_classes,
            [DicomJsonRenderer, ApplicationJsonDicomRenderer],
        )
        self.assertNotIn(JSONRenderer, self.view_class.renderer_classes)

    def test_builtin_json_renderer_cannot_render_datasets(self):
        # Why the mixin must assign rather than append: the built-in
        # JSONRenderer chokes on the native-model payload (round-2 #3).
        with self.assertRaises(TypeError):
            JSONRenderer().render(dataset([("00080060", "CS", "CT")]))

    def test_accept_dicom_json(self):
        response = self._get(accept="application/dicom+json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.accepted_media_type, "application/dicom+json")
        self.assertEqual(
            json.loads(response.rendered_content.decode()), self.expected_body
        )

    def test_accept_application_json(self):
        response = self._get(accept="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.accepted_media_type, "application/json")
        self.assertEqual(
            json.loads(response.rendered_content.decode()), self.expected_body
        )

    def test_wildcard_accept_negotiates_to_dicom_json(self):
        # DicomJsonRenderer is first, so */* (and a missing Accept header)
        # get application/dicom+json — the QIDO default (§10.6.2).
        response = self._get(accept="*/*")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.accepted_media_type, "application/dicom+json")
        self.assertEqual(
            json.loads(response.rendered_content.decode()), self.expected_body
        )

    def test_format_suffix_selects_json_alias(self):
        # A '.json' URL (routed via DRF's format_suffix_patterns) passes the
        # format kwarg, filtering negotiation to the alias renderer.
        response = self._get(format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.accepted_media_type, "application/json")
        self.assertEqual(
            json.loads(response.rendered_content.decode()), self.expected_body
        )

    def test_format_query_param_selects_json_alias(self):
        # ?format=json is DRF's URL_FORMAT_OVERRIDE (on by default); it
        # selects the alias, never the built-in JSONRenderer.
        response = self._get(path="/?format=json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.accepted_media_type, "application/json")
        self.assertEqual(
            json.loads(response.rendered_content.decode()), self.expected_body
        )

    def test_unacceptable_accept_gets_406(self):
        response = self._get(accept="text/html")
        self.assertEqual(response.status_code, 406)
        self.assertEqual(
            json.loads(response.rendered_content.decode())["detail"],
            "Could not satisfy the request Accept header.",
        )
