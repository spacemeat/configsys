# jujutsu: alias `jj` to the tarball-installed static binary (flat — the musl tarball unpacks `jj` at
# the install root). No-ops where jj is native on PATH.
_jj=$(cs_loc jujutsu)
[ -n "$_jj" ] && [ -x "$_jj/jj" ] && alias jj="$_jj/jj"
unset _jj
