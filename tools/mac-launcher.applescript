on run args
	set localURL to "http://192.168.75.1:8772/"
	set remoteURL to "http://192.0.2.10:18773/"
	set consoleURL to remoteURL
	try
		set response to do shell script "/usr/bin/curl --noproxy '*' --silent --fail --connect-timeout 1 --max-time 2 " & quoted form of (localURL & "api/cellular-rate")
		if response contains "down_mb_s" and response contains "up_mb_s" then set consoleURL to localURL
	end try
	if args contains "--print-url" then return consoleURL
	set openFlags to "-a "
	if args contains "--background" then set openFlags to "-g -a "
	do shell script "/usr/bin/open " & openFlags & quoted form of "/Applications/Microsoft Edge.app" & " " & quoted form of consoleURL
end run
