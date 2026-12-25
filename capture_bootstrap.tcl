# The profile and autoload search path belong to the isolated Capture worker.
proc siReviewAcceptInit {args} {return true}

proc siReviewProgress {message} {
    set out [open [file join $::siReviewJob capture-progress.txt] w]
    puts $out $message
    close $out
}

proc siReviewExit {} {
    siReviewProgress "closing worker"
    if {[catch {Menu "File::Exit"} message]} {
        siReviewProgress "worker exit command failed: $message"
    }
}

proc siReviewRun {} {
    set input [open [file join $::siReviewJob capture.pid] r]
    set expected [string trim [read $input]]
    close $input
    if {[pid] ne $expected || [info exists ::siReviewStarted]} {return}
    set ::siReviewStarted 1
    set status [catch {source -encoding utf-8 [file join $::siReviewJob capture-operation.tcl]} message]
    set result [file join $::siReviewJob capture-result.txt]
    set out [open "${result}.tmp" w]
    fconfigure $out -encoding utf-8
    puts $out [pid]
    puts $out $status
    puts $out $message
    close $out
    file rename -force "${result}.tmp" $result
    after 250 siReviewExit
}

proc siReviewSchedule {args} {
    after 1500 siReviewRun
}

RegisterAction "_cdnOrOnInitComplete" "siReviewAcceptInit" "" "siReviewSchedule" ""
