// A ribbed, iridescent torus knot. Orthographic z-buffer, lit with virtual strip lights.
#include <cmath>
#include <algorithm>
#include <cstdio>
#include <cstdlib>
#include <vector>
using namespace std;
const double pi=acos(-1.);
struct V {
 double x,y,z;
 V operator+(V b)const{return {x+b.x,y+b.y,z+b.z};}
 V operator-(V b)const{return {x-b.x,y-b.y,z-b.z};}
 V operator*(double s)const{return {x*s,y*s,z*s};}
 double dot(V b)const{return x*b.x+y*b.y+z*b.z;}
 V cross(V b)const{return {y*b.z-z*b.y,z*b.x-x*b.z,x*b.y-y*b.x};}
 V unit()const{return *this*(1/sqrt(dot(*this)));}
 V rz(double a)const{return {x*cos(a)-y*sin(a),x*sin(a)+y*cos(a),z};}
 V rx(double a)const{return {x,y*cos(a)-z*sin(a),y*sin(a)+z*cos(a)};}
};
constexpr int S=980, N=1440, M=112;
struct Vertex{V p,c;};
float depth[S*S];
unsigned char buf[S*S*4];
void tri(Vertex a,Vertex b,Vertex c){
 V p=a.p,d=b.p-p,e=c.p-p;
 double det=d.x*e.y-d.y*e.x;
 if(abs(det)<1e-6)return;
 int l=max(0,int(ceil(min({p.x,b.p.x,c.p.x})))),r=min(S-1,int(max({p.x,b.p.x,c.p.x})));
 int t=max(0,int(ceil(min({p.y,b.p.y,c.p.y})))),h=min(S-1,int(max({p.y,b.p.y,c.p.y})));
 for(int y=t;y<=h;y++)for(int x=l;x<=r;x++){
  double u=((x-p.x)*e.y-(y-p.y)*e.x)/det,v=((y-p.y)*d.x-(x-p.x)*d.y)/det;
  if(u< -1e-6||v< -1e-6||u+v>1.000001)continue;
  int k=y*S+x;
  double z=p.z+d.z*u+e.z*v;
  if(z<=depth[k])continue;
  depth[k]=z;
  V col=a.c*(1-u-v)+b.c*u+c.c*v;
  auto channel=[](double z){return (unsigned char)clamp(z,0.,255.);};
  buf[4*k]=channel(col.x);buf[4*k+1]=channel(col.y);buf[4*k+2]=channel(col.z);buf[4*k+3]=255;
 }
}
double glow(double a,double width){return exp(-a*a/(width*width));}
void frame(double f){
 fill_n(depth,S*S,-10.f); fill_n(buf,S*S*4,0);
 auto path=[=](double u){
   double r=2+.79*cos(3*u);
   return V{r*cos(2*u),r*sin(2*u),1.02*sin(3*u)}.rz(.4+f*.21).rx(-.54+.25*sin(f*1.3)).rz(-.23-f*.38);
 };
 Vertex grid[2][M];
 for(int i=0;i<=N;i++){
   double u=i*2*pi/N;
   V c=path(u),t=(path(u+.0001)-path(u-.0001)).unit(),p=t.cross({0,0,1}).unit(),q=p.cross(t);
   double rib=cos(120*u),seam=glow(rib+1,.16);
   for(int j=0;j<M;j++){
     double a=j*2*pi/M;
     V n=p*cos(a)+q*sin(a);
     V loc=c+n*(.692+.006*rib);
     V m=(n+t*(.088*sin(120*u))).unit();
     V h=m*(2*m.z)-V{0,0,1};
     double w=h.y+.38*h.x-.14*h.z, edge=pow(1-abs(n.z),2);
     V col=V{22,14,66}+V{71,51,175}*glow(w+.31,.42)
          +V{102,72,160}*glow(w+.66,.18)+V{88,168,230}*glow(w+.65,.095)
          +V{122,109,202}*glow(w-.62,.34)+V{145,191,240}*glow(w-.46,.075)
          +V{175,235,198}*glow(w+.035,.042)+V{119,64,180}*edge
          +V{109,195,248}*glow(h.x-.6,.21)*glow(h.y+.1,.52)
          +V{161,114,110}*glow(h.x+.81,.15)*glow(h.y-.4,.3);
     col=col*((.84+.16*c.z)*(.98-.42*seam)*(.7+.3*max(0.,n.z)));
     grid[i%2][j]={{S*.5+loc.x*137,S*.5+loc.y*137,loc.z},col};
   }
   if(i)for(int j=0;j<M;j++){
     int k=(j+1)%M;
     auto &l=grid[i%2],&r=grid[1-i%2];
     tri(l[j],l[k],r[j]);tri(r[k],l[k],r[j]);
   }
 }
 fwrite(buf,1,sizeof(buf),stdout);
}
int main(int argc,char** argv){
 int n=argc>1?atoi(argv[1]):1;
 for(int i=0;i<n;i++)frame(i/30.);
}
