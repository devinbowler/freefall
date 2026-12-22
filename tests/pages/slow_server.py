"""A local web server whose pages take as long as asked, for tests\\test_slow.py.

/page?head=S&img=S[&title=T][&change=S]: the HTML arrives after ``head`` seconds and holds
an image that takes ``img`` seconds, so a page can be slow to start, slow to finish (or
never finish, like a site full of adverts), or both; with ``change`` the page alters
itself that many seconds after it is shown. /blank?d=S: the page begins to arrive at
once but stays empty for ``d`` seconds. ``once=1`` makes either slow the first time only.
``Server.pages`` counts how often a page was asked for (to see a reload happen)."""
import http.server, socketserver, sys, threading, time, urllib.parse

class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    def log_message(self, *a): pass
    def do_GET(self):
        url = urllib.parse.urlparse(self.path); q = urllib.parse.parse_qs(url.query)
        num = lambda k: float(q.get(k, ["0"])[0])
        try:
            if url.path == "/page":
                self.server.pages += 1
                first = self.server.pages == 1
                if q.get("once") and not first:     # slow the first time only
                    q["head"], q["img"] = ["0"], ["0"]
                time.sleep(num("head"))
                title = q.get("title", ["VP slow page"])[0]
                img = f'<img src="/img?d={num("img")}&n={time.time()}" width="40" height="40">' if num("img") else ""
                change = ("<script>setTimeout(function(){document.body.style.background='#1d3557';"
                          "document.body.insertAdjacentHTML('beforeend','<h1 style=\"color:#fff;"
                          "font-size:90px\">Their move</h1>')}, %d)</script>" % int(num("change") * 1000)
                          if num("change") else "")
                body = (f"<!doctype html><html><head><title>{title}</title></head><body>"
                        f"<h1>Loaded part</h1><button>Add to cart</button>{img}<p>End.</p>"
                        f"<div style='font-size:60px'>{'Some of the page. ' * 12}</div>{change}"
                        "</body></html>").encode()
                self.send_response(200); self.send_header("Content-Type", "text/html"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
            elif url.path == "/blank":
                self.server.pages += 1
                title = q.get("title", ["VP blank page"])[0]
                wait = 0.0 if (q.get("once") and self.server.pages > 1) else num("d")
                self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers()
                self.wfile.write(f"<!doctype html><html><head><title>{title}</title></head><body>".encode())
                self.wfile.flush()
                time.sleep(wait)
                self.wfile.write((f"<h1>Here at last</h1><div style='font-size:60px'>"
                                  f"{'Some of the page. ' * 12}</div></body></html>").encode())
            elif url.path == "/img":
                time.sleep(num("d"))
                png = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de0000000c4944415408d763f8cfc000000301010018dd8db00000000049454e44ae426082")
                self.send_response(200); self.send_header("Content-Type", "image/png"); self.send_header("Content-Length", str(len(png))); self.end_headers(); self.wfile.write(png)
            else:
                self.send_response(404); self.end_headers()
        except (BrokenPipeError, ConnectionError):
            pass

class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    pages = 0

def start(port=0):
    server = Server(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server

if __name__ == "__main__":
    s = start(int(sys.argv[1]) if len(sys.argv) > 1 else 0); print(s.server_address[1], flush=True); time.sleep(3600)
