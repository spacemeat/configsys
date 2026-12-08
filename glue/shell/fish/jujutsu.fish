# jujutsu: alias `jj` to the tarball-installed binary (flat at the install root). No-ops where native.
set -l loc (cs_loc jujutsu)
test -n "$loc"; and test -x "$loc/jj"; and alias jj "$loc/jj"
