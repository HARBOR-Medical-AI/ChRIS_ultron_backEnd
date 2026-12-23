"""Check that ``just pull-pfcon`` knows the pfcon images of the compose stacks.

The recipe pulls only the published images, by names written in the justfile. If the
compose files named others by default, it would stop pulling and nothing would fail.
Run in the dev image by ``just scripts-test``.
"""

import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent

#: the compose file that names each storage mode's op-job image, and the image's suffix
OP_IMAGES = {
    "docker-compose.yml": "",
    "docker-compose_swift.yml": "-swift",
    "docker-compose_s3.yml": "-s3",
}


def pfcon_service(compose_file):
    """Return the pfcon service of a compose file at the repository's root."""
    return yaml.safe_load((ROOT / compose_file).read_text())["services"]["pfcon"]


def default_of(value):
    """Return the default of a compose value written ``${NAME:-default}``."""
    match = re.fullmatch(r"\$\{\w+:-(.+)\}", value)
    return match and match[1]


class PfconImagesTests(unittest.TestCase):
    def setUp(self):
        justfile = (ROOT / "justfile").read_text()
        self.recipe = re.search(r"^pull-pfcon:\n(?:[ \t].*\n)+", justfile, re.M)[0]
        # what the recipe takes for the published pfcon image, then for its op-job image
        self.pfcon, self.op_job = re.findall(r"grep -Eqx '(.+?)'", self.recipe)

    def test_the_recipe_pulls_the_default_pfcon_image(self):
        image = default_of(pfcon_service("docker-compose.yml")["image"])

        self.assertRegex(image, f"^{self.pfcon}$")
        self.assertIn(f"for image in {image} ", self.recipe)

    def test_the_recipe_pulls_the_default_op_job_image_of_each_storage_mode(self):
        for compose_file, suffix in OP_IMAGES.items():
            with self.subTest(compose_file=compose_file):
                environment = pfcon_service(compose_file)["environment"]
                image = default_of(environment["PFCON_OP_IMAGE"])

                self.assertRegex(image, f"^{self.op_job}$")
                self.assertTrue(image.endswith(f"/pfconopjob{suffix}"), image)


if __name__ == "__main__":
    unittest.main()
