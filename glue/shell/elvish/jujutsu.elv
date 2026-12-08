# jujutsu: alias `jj` to the configsys-managed binary (flat at the install root). No-op where native on PATH.
use path
var loc = (cs-loc jujutsu)
if (and (not-eq $loc '') (path:is-regular $loc/jj)) {
  edit:add-var jj~ {|@a| (external $loc/jj) $@a }
}
