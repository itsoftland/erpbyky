# from http.server import BaseHTTPRequestHandler, HTTPServer
# import json

# class H(BaseHTTPRequestHandler):
#     def do_POST(self):
#         length = int(self.headers.get("Content-Length") or 0)
#         raw = self.rfile.read(length)
#         print("\n>>", self.path, flush=True)
#         for h in ("Authorization", "X-Byky-Timestamp", "X-Byky-Signature"):
#             if self.headers.get(h):
#                 print(f"   {h}: {self.headers[h][:40]}", flush=True)
#         try:
#             print(json.dumps(json.loads(raw), indent=2), flush=True)
#         except ValueError:
#             print("   (not JSON)", raw[:200], flush=True)
#         out = json.dumps({"status": "received"}).encode()
#         self.send_response(200)
#         self.send_header("Content-Type", "application/json")
#         self.send_header("Content-Length", str(len(out)))
#         self.end_headers()
#         self.wfile.write(out)

#     def log_message(self, *args):
#         pass  # silence the default request log

# HTTPServer(("0.0.0.0", 9000), H).serve_forever()