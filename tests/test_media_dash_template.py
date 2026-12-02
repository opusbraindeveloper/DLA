import unittest

from drive_downloader.media_dash_template import (
    DASHTemplateError, MAX_INTEGER, expand_template,
)


class DASHTemplateTests(unittest.TestCase):
    def test_substitutes_identifiers_and_numeric_padding(self):
        self.assertEqual(
            expand_template("$RepresentationID$/$Bandwidth$/$Number%05d$/$Time$",
                            representation_id="video-main", bandwidth=128000,
                            number=12, time=9000),
            "video-main/128000/00012/9000",
        )

    def test_escape_is_single_pass(self):
        self.assertEqual(expand_template("x/$$Number$$/$RepresentationID$",
                                         representation_id="$Number$"),
                         "x/$Number$/$Number$")
        self.assertEqual(expand_template("$$$Number$", number=4), "$4")

    def test_requires_only_referenced_values(self):
        self.assertEqual(expand_template("constant/path"), "constant/path")
        for template in ("$RepresentationID$", "$Bandwidth$", "$Number$", "$Time$"):
            with self.subTest(template=template), self.assertRaises(DASHTemplateError):
                expand_template(template)

    def test_rejects_unknown_malformed_and_representation_format(self):
        for template in ("$Unknown$", "$Number", "$Number%03x$",
                         "$Number%03dextra$", "$RepresentationID%02d$", "a$b$"):
            with self.subTest(template=template), self.assertRaises(DASHTemplateError):
                expand_template(template, number=2, representation_id="id")

    def test_rejects_invalid_integer_values(self):
        for value in (True, -1, MAX_INTEGER + 1, 1.0, "3"):
            with self.subTest(value=value), self.assertRaises(DASHTemplateError):
                expand_template("$Number$", number=value)
        self.assertEqual(expand_template("$Number$", number=MAX_INTEGER), str(MAX_INTEGER))

    def test_rejects_bad_representation_ids_and_controls(self):
        for template, rep in (("$RepresentationID$", ""),):
            self.assertEqual(expand_template(template, representation_id=rep), "")
        for template, rep in (("bad\ntext", None), ("$RepresentationID$", "bad\x7f"),
                              ("$RepresentationID$", 4), ("$RepresentationID$", "x" * 16385)):
            with self.subTest(template=template), self.assertRaises(DASHTemplateError) as error:
                expand_template(template, representation_id=rep)
            self.assertNotIn("bad", str(error.exception))

    def test_bounds_input_output_and_width(self):
        self.assertEqual(len(expand_template("a" * 16384)), 16384)
        for template in ("a" * 16385, "$Number%65d$", "$Number%" + "9" * 5000 + "d$"):
            with self.subTest(length=len(template)), self.assertRaises(DASHTemplateError):
                expand_template(template, number=1)
        with self.assertRaises(DASHTemplateError):
            expand_template("$RepresentationID$", representation_id="x" * 16384 + "x")

    def test_output_limit_and_sanitized_error(self):
        with self.assertRaises(DASHTemplateError) as error:
            expand_template("$RepresentationID$/$RepresentationID$", representation_id="secret/" + "x" * 8190)
        self.assertEqual(str(error.exception), 'dash_template_output')
        self.assertNotIn("secret", str(error.exception))


if __name__ == "__main__":
    unittest.main()
