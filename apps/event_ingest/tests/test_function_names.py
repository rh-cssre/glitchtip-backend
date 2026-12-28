import time

from django.test import SimpleTestCase

from sentry.stacktraces.functions import trim_function_name


class TrimFunctionNameTestCase(SimpleTestCase):
    def test_trailers_are_removed(self):
        for function, expected in [
            ("void ns::Foo::bar(int) const &", "ns::Foo::bar"),
            ("ns::Foo::bar(int) const&&", "ns::Foo::bar"),
            ("ns::is_const", "ns::is_const"),
            ("<Foo as Bar<Baz>>::run", "Foo::run"),
        ]:
            with self.subTest(function=function):
                self.assertEqual(trim_function_name(function, "native"), expected)

    def test_hostile_names_are_cheap(self):
        for function in ("f" + "&" * 32_000, "{lambda(" * 25_000):
            with self.subTest(function=function[:10]):
                start = time.process_time()
                trim_function_name(function, "native")
                self.assertLess(time.process_time() - start, 2)

    def test_deep_generics_do_not_overflow_the_stack(self):
        trim_function_name("<" * 2000 + ">" * 2000, "native")
