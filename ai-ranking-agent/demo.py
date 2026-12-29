from boards import board
def demo():
    names=['Nova Prime','Orion S','Aurora 3','Vega Max','Sol One','Polaris']
    rows=[dict(id=str(i),name=n,performance_v3={'mean_output_tokens_per_second':s}) for i,(n,s) in enumerate(zip(names,[245,219,193,167,152,126]))]
    return board(1,{},rows)
if __name__=='__main__':
    from render import render
    render(demo(),'2026-12-29','',True)
