import argparse,json,sys,time
VERSION="0.1.0"
def main():
    ap=argparse.ArgumentParser(); ap.add_argument("command",choices=["version","self-test","serve"]); a=ap.parse_args()
    if a.command=="version": print(json.dumps({"service":"agentoria-runner","version":VERSION})); return
    if a.command=="self-test": print(json.dumps({"status":"ok","service":"agentoria-runner","version":VERSION})); return
    print(json.dumps({"event":"ready","service":"agentoria-runner","version":VERSION}),flush=True)
    for line in sys.stdin:
        if line.strip()=="shutdown": break
        if line.strip()=="ping": print(json.dumps({"event":"pong"}),flush=True)
    print(json.dumps({"event":"stopped"}),flush=True)
if __name__=="__main__": main()
