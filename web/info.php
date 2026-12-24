<?php
header("Content-Type: text/plain");
echo "Server: U WebServer\n";
echo "PHP Version: php2u transpiled\n";
echo "Method: " . $_SERVER['REQUEST_METHOD'] . "\n";
echo "Path: " . $_SERVER['REQUEST_URI'] . "\n";
?>
