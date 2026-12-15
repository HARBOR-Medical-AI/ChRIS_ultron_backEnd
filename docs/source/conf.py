# -*- coding: utf-8 -*-

# The Sphinx build configuration of the chris ultron backend docs, made by
# sphinx-quickstart on Thu Jun 16 09:24:54 2016. Sphinx runs it from this folder.
# Every option has a default, and an option left out here keeps it.

# -- General configuration ------------------------------------------------

# Sphinx extension module names: Sphinx's own ('sphinx.ext.*') or custom ones.
extensions = [
    "sphinx.ext.autodoc",
    "sphinx.ext.doctest",
    "sphinx.ext.intersphinx",
    "sphinx.ext.todo",
    "sphinx.ext.coverage",
    "sphinx.ext.mathjax",
    "sphinx.ext.ifconfig",
    "sphinx.ext.viewcode",
    "sphinx.ext.githubpages",
    "sphinxcontrib.httpdomain",
]

# Add any paths that contain templates here, relative to this directory.
templates_path = ["_templates"]

# The suffix of source filenames. A list of suffixes is allowed too.
source_suffix = ".rst"

# The master toctree document.
master_doc = "index"

# General information about the project.
project = "chris ultron backend"
copyright = "2016, FNNDSC Devs"  # pylint: disable=redefined-builtin
author = "FNNDSC Devs"

# The version info for |version| and |release| and other places in the built docs.
# The short X.Y version.
version = "0.0.1"
# The full version, including alpha/beta/rc tags.
release = "0.0.1"

# The language of the content Sphinx generates. Translation through gettext catalogs
# uses it too: then it is usually set from the command line.
language = None

# Patterns, relative to the source directory, of files and directories to ignore when
# looking for source files. They apply to html_static_path and html_extra_path too.
exclude_patterns = []

# The name of the Pygments (syntax highlighting) style to use.
pygments_style = "sphinx"

# If true, `todo` and `todoList` produce output, else they produce nothing.
todo_include_todos = True


# -- Options for HTML output ----------------------------------------------

# The theme of HTML and HTML Help pages. See the documentation for the built-in ones.
html_theme = "alabaster"

# Paths of custom static files, such as style sheets, relative to this directory. They
# are copied after the built-in static files: a "default.css" here overwrites Sphinx's.
html_static_path = ["_static"]

# Output file base name for HTML help builder.
htmlhelp_basename = "chrisultronbackenddoc"

# -- Options for LaTeX output ---------------------------------------------

# Options such as papersize, pointsize, preamble and figure_align: all keep defaults.
latex_elements = {}

# The LaTeX files of the document tree. Each tuple holds
# `(source start file, target name, title, author, documentclass)`. The documentclass
# is howto, manual or a class of one's own.
latex_documents = [
    (
        master_doc,
        "chrisultronbackend.tex",
        "chris ultron backend Documentation",
        "FNNDSC Devs",
        "manual",
    ),
]


# -- Options for manual page output ---------------------------------------

# One entry per manual page. Each tuple holds
# `(source start file, name, description, authors, manual section)`.
man_pages = [
    (
        master_doc,
        "chrisultronbackend",
        "chris ultron backend Documentation",
        [author],
        1,
    )
]


# -- Options for Texinfo output -------------------------------------------

# The Texinfo files of the document tree. Each tuple holds `(source start file,
# target name, title, author, dir menu entry, description, category)`.
texinfo_documents = [
    (
        master_doc,
        "chrisultronbackend",
        "chris ultron backend Documentation",
        author,
        "chrisultronbackend",
        "One line description of project.",
        "Miscellaneous",
    ),
]


# -- Options for Epub output ----------------------------------------------

# Bibliographic Dublin Core info.
epub_title = project
epub_author = author
epub_publisher = author
epub_copyright = copyright

# A list of files that should not be packed into the epub file.
epub_exclude_files = ["search.html"]


# Example configuration for intersphinx: refer to the Python standard library.
intersphinx_mapping = {"https://docs.python.org/": None}
