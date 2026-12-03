import asyncio, os
import uvicorn
from bot import main as bot_main
async def run_bot(): await bot_main()
async def main():
    config=uvicorn.Config('server:app',host=os.getenv('HOST','0.0.0.0'),port=int(os.getenv('PORT','3000')),log_level='info',proxy_headers=True,forwarded_allow_ips='*')
    server=uvicorn.Server(config)
    await asyncio.gather(server.serve(),run_bot())
if __name__=='__main__': asyncio.run(main())
