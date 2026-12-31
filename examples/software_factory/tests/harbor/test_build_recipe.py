"""The benchmark build recipe applies to the repository's own production Dockerfile."""

import unittest

from examples.software_factory.harbor import launch
from examples.software_factory.harbor.build_recipe import PYTHON_IMAGE, native_recipe


class RepositoryRecipe(unittest.TestCase):
    def test_the_production_builder_takes_the_pinned_toolchain_without_apt(self):
        recipe = native_recipe((launch.ROOT / "Dockerfile").read_text())
        builder = recipe.split("FROM py-builder AS local-models")[0]
        stage = builder.split("FROM " + PYTHON_IMAGE + " AS py-builder\n", 1)
        self.assertEqual(len(stage), 2)
        self.assertNotIn("apt-get", stage[1])


if __name__ == "__main__":
    unittest.main()
