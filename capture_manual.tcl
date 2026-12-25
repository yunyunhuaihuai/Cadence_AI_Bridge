# Run only on explicit user invocation from Capture. Keep each operation on a fresh copy.
proc siReviewProgress {message} {puts $message}
set pristine [file join $review_folder project]
set run [file join $review_folder work-[clock milliseconds]]
file copy $pristine $run
set design [string map [list $pristine $run] $review_design]
set project [string map [list $pristine $run] $review_project]
if {$design ne $project} {
    set fd [open $project rb]
    set projectText [read $fd]
    close $fd
    set from [string map {/ \\} $pristine]
    set to [string map {/ \\} $run]
    set fd [open $project wb]
    puts -nonewline $fd [string map -nocase [list $from $to $pristine $run] $projectText]
    close $fd
}
file copy -force $design [file join $review_folder capture-input.dsn]
