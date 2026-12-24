<?php
header("Content-Type: application/json");
$name = isset($_GET['name']) ? $_GET['name'] : 'world';
echo json_encode(array('greeting' => 'Hello, ' . $name . '!'));
?>
