# jujutsu: alias `jj` to the configsys-managed binary (flat at the install root). No-op where native on PATH.
$env.__cs_jj = (do { let loc = (cs-loc jujutsu); if (($loc != "") and ($"($loc)/jj" | path exists)) { $"($loc)/jj" } else { "" } })
def --wrapped jj [...rest] { if ($env.__cs_jj? | is-not-empty) { ^$env.__cs_jj ...$rest } else { ^jj ...$rest } }
